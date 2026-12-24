#!/usr/bin/env python3
"""Release tooling: guard, stage, publish and verify the exact archive bytes that were tested.

Nothing here writes to GitHub unless a manual main-branch run supplies the sha256 of the tested
archive and the full commit it was built from, and every guard passes. Publication is two steps: a
draft is created and re-downloaded (stage), and a second approval publishes that same draft.
Every GitHub call goes through `gh`, so tests substitute a recording stand-in.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import archive  # noqa: E402
import versions  # noqa: E402
import workflows  # noqa: E402

SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
PREREQUISITES = (
    "Linux x86-64 desktop with Python 3.12 or newer, PyGObject, GTK 3, WebKitGTK 4.1, GStreamer "
    "(WAV playback), FFmpeg and SQLite with FTS5. Optional: NumPy and cryptography for the "
    "ChatGPT sign-in; the speech environment and Gemma model are separate, explicit downloads."
)


class Refused(Exception):
    pass


def real_gh(args, cwd=None, token=None):
    env = None
    if token is not None:
        env = {**os.environ, "GH_TOKEN": token}
    result = subprocess.run(["gh", *args], capture_output=True, text=True, cwd=cwd, env=env)
    return result.returncode, result.stdout, result.stderr


def lock_check_gh(args):
    """gh with the separate lock-check token; without one the settings cannot be read."""
    token = os.environ.get("GH_LOCK_TOKEN")
    if not token:
        return 1, "", "no lock-check token is available"
    return real_gh(args, token=token)


def _read(gh, args, what):
    code, out, err = gh(args)
    if code:
        raise Refused(f"cannot verify {what}: {err.strip() or 'gh failed'}")
    return out


def tag_exists(gh, repo: str, tag: str) -> bool:
    """True if the tag ref exists, even with its release deleted; unverifiable counts as refusal."""
    code, _out, err = gh(["api", f"repos/{repo}/git/ref/tags/{tag}"])
    if code == 0:
        return True
    if "404" in err or "Not Found" in err:
        return False
    raise Refused(f"cannot verify that {tag} is unused: {err.strip() or 'gh failed'}")


def release_states(gh, repo: str, tag: str) -> list[str]:
    """'draft' or 'published' for each release already using the tag name."""
    # The tag is a validated vX.Y.Z, so it is safe inside the jq program.
    out = _read(
        gh,
        ["api", "--paginate", f"repos/{repo}/releases", "--jq",
         f'.[] | select(.tag_name == "{tag}") | if .draft then "draft" else "published" end'],
        "existing releases",
    )
    return out.split()


def remote_guards(gh, repo: str, tag: str, commit: str, staged_draft: bool) -> None:
    info = json.loads(_read(gh, ["api", f"repos/{repo}"], "repository visibility"))
    if info.get("private") is not True:
        raise Refused(f"{repo} is not confirmed private")
    if tag_exists(gh, repo, tag):
        raise Refused(f"tag {tag} already exists and tags are never moved or reused")
    states = release_states(gh, repo, tag)
    if states != (["draft"] if staged_draft else []):
        raise Refused(f"existing releases for {tag}: {states or 'none'}; expected "
                      f"{'exactly the staged draft' if staged_draft else 'none'}")
    status = _read(gh, ["api", f"repos/{repo}/compare/{commit}...main", "--jq", ".status"],
                   "main ancestry").strip()
    if status not in ("identical", "ahead"):
        raise Refused(f"commit {commit} is not on main (compare status {status!r})")


def preflight(root: Path, version: str, assets: Path, event: str, ref: str, repo: str,
              commit: str, gh, staged_draft: bool = False) -> tuple[str, dict]:
    """Guards in order; every GitHub call is a read. Returns the archive sha256 and manifest."""
    if event != "workflow_dispatch":
        raise Refused(f"event {event!r} is not a manual release run")
    if ref != "refs/heads/main":
        raise Refused(f"ref {ref!r} is not refs/heads/main")
    if not COMMIT.fullmatch(commit):
        raise Refused("a full 40-character commit sha is required")
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
    if head.stdout.strip() != commit:
        raise Refused("the checkout is not the commit being released")
    errors = versions.check_versions(root, tag=f"v{version}")
    if errors:
        raise Refused("; ".join(errors))
    try:
        digest, manifest = archive.verify_assets(assets, version)
    except (archive.ArchiveError, OSError, ValueError, KeyError) as error:
        raise Refused(f"release assets are not publishable: {error}") from error
    if manifest["commit"] != commit:
        raise Refused("the archive was built from a different commit")
    errors = workflows.check_all(root)
    if errors:
        raise Refused("workflow policy: " + "; ".join(errors))
    remote_guards(gh, repo, f"v{version}", commit, staged_draft)
    return digest, manifest


def lock_guards(lock_gh, repo: str) -> None:
    """Read today's immutable-release and reviewer settings; an unreadable answer is a refusal.

    The default workflow token cannot read these settings, so the lock-check token is separate and
    only this function uses it. Refusing here leaves the read-only operator fallback in
    docs/RELEASING.md.
    """
    try:
        enabled = _read(lock_gh, ["api", f"repos/{repo}/immutable-releases", "--jq", ".enabled"],
                        "the current immutable-release setting").strip()
        if enabled != "true":
            raise Refused("immutable releases are not currently enabled")
        for name in ("release", "release-publish"):
            kinds = _read(
                lock_gh,
                ["api", f"repos/{repo}/environments/{name}", "--jq",
                 '[.protection_rules[].type] | join(",")'],
                f"the protection of environment {name}",
            ).strip().split(",")
            if "required_reviewers" not in kinds:
                raise Refused(f"environment {name} does not currently require reviewers")
    except Refused as error:
        raise Refused(f"{error}; use the read-only operator fallback") from error


def _approved(root, version, digest, approved_sha256):
    if not SHA256.fullmatch(approved_sha256 or ""):
        raise Refused("publication needs the approved archive sha256 from a rehearsal run")
    if approved_sha256 != digest:
        raise Refused(f"approved sha256 {approved_sha256} is not the tested archive {digest}")
    if versions.release_date(root, version) == "Unreleased":
        raise Refused("the CHANGELOG.md entry still says Unreleased")


def compose_notes(root: Path, version: str, manifest: dict) -> str:
    return (
        versions.release_notes(root, version)
        + "\n### Release details\n\n"
        f"- Commit: `{manifest['commit']}`\n"
        f"- Archive: `{manifest['archive']['name']}`, {manifest['archive']['size']} bytes, "
        f"sha256 `{manifest['archive']['sha256']}`\n"
        "- Checks: the full `tools/check.sh` gate passed on this commit in the same workflow run "
        "(tests, probes, reproducible archive, extracted desktop launch) before staging.\n"
        f"- Prerequisites: {PREREQUISITES}\n"
        "- Migration: none. The library lives in the user's data folder and is untouched by "
        "replacing the program files.\n"
        "- Rollback: install the previous release archive; back up the lecture-atlas data folder "
        "first if a release changes the library format.\n"
    )


def find_release_id(version: str, repo: str, gh) -> str:
    rows = _read(
        gh,
        ["api", "--paginate", f"repos/{repo}/releases", "--jq",
         f'.[] | select(.tag_name == "v{version}") | .id'],
        "the staged draft",
    ).split()
    if len(rows) != 1:
        raise Refused(f"expected exactly one release for v{version}, found {len(rows)}")
    return rows[0]


def inspect_draft(version: str, repo: str, release_id: str, assets: Path, commit: str, gh) -> dict:
    """Compare draft release `release_id` with the tested originals byte for byte."""
    tag = f"v{version}"
    info = json.loads(_read(gh, ["api", f"repos/{repo}/releases/{release_id}"], "the staged draft"))
    if str(info.get("id")) != release_id or info.get("tag_name") != tag:
        raise Refused(f"release {release_id} is not the staged draft for {tag}")
    if info.get("draft") is not True or info.get("target_commitish") != commit:
        raise Refused(f"release {release_id} is not a draft targeting {commit}")
    originals = {p.name: p.read_bytes() for p in assets.iterdir()}
    if sorted(originals) != sorted([archive.archive_name(version), "MANIFEST.json", "SHA256SUMS"]):
        raise Refused(f"the tested assets are not exactly the three release files: {sorted(originals)}")
    with tempfile.TemporaryDirectory() as tmp:
        _read(gh, ["release", "download", tag, "--repo", repo, "--dir", tmp], "the draft's assets")
        downloaded = {p.name: p.read_bytes() for p in Path(tmp).iterdir()}
    if downloaded != originals:
        raise Refused("the draft's attachments are not byte-identical to the tested originals")
    return {
        "release_id": release_id,
        "target": commit,
        **{n: hashlib.sha256(d).hexdigest() for n, d in sorted(originals.items())},
    }


def stage(root, version, assets, event, ref, repo, commit, approved_sha256, gh, lock_gh=None) -> dict:
    digest, manifest = preflight(root, version, assets, event, ref, repo, commit, gh)
    _approved(root, version, digest, approved_sha256)
    lock_guards(lock_gh or gh, repo)
    tag = f"v{version}"
    names = [str(assets / n) for n in (archive.archive_name(version), "MANIFEST.json", "SHA256SUMS")]
    with tempfile.TemporaryDirectory() as tmp:
        notes = Path(tmp) / "notes.md"
        notes.write_text(compose_notes(root, version, manifest))
        # A draft holds the assets without creating the tag; publishing later locks both.
        _read(gh, ["release", "create", tag, *names, "--repo", repo, "--draft", "--title", tag,
                   "--target", commit, "--notes-file", str(notes)], "draft creation")
    return inspect_draft(version, repo, find_release_id(version, repo, gh), assets, commit, gh)


def publish(root, version, assets, event, ref, repo, commit, approved_sha256, release_id, gh,
            lock_gh=None) -> dict:
    """Second approval: recheck that exact draft against the originals, then publish that id."""
    digest, _manifest = preflight(root, version, assets, event, ref, repo, commit, gh, staged_draft=True)
    _approved(root, version, digest, approved_sha256)
    lock_guards(lock_gh or gh, repo)
    fingerprints = inspect_draft(version, repo, release_id, assets, commit, gh)
    _read(gh, ["api", "--method", "PATCH", f"repos/{repo}/releases/{release_id}", "-F", "draft=false"],
          "publication")
    return fingerprints


def verify_published(version: str, repo: str, approved_sha256: str, commit: str, gh,
                     keep: Path | None = None) -> None:
    """Private, immutable, signed, at the approved commit, with every attachment re-downloaded."""
    tag = f"v{version}"
    info = json.loads(_read(gh, ["api", f"repos/{repo}"], "repository visibility"))
    if info.get("private") is not True:
        raise Refused(f"{repo} is not confirmed private")
    release = json.loads(_read(gh, ["api", f"repos/{repo}/releases/tags/{tag}"], f"release {tag}"))
    if release.get("draft") or not release.get("immutable"):
        raise Refused(f"{tag} is not a published immutable release")
    ref = json.loads(_read(gh, ["api", f"repos/{repo}/git/ref/tags/{tag}"], f"tag {tag}"))
    if ref["object"]["sha"] != commit:
        raise Refused(f"tag {tag} does not point at the tested commit {commit}")
    with tempfile.TemporaryDirectory() as tmp:
        folder = keep or Path(tmp)
        folder.mkdir(parents=True, exist_ok=True)
        _read(gh, ["release", "download", tag, "--repo", repo, "--dir", str(folder)], f"{tag} assets")
        want = sorted([archive.archive_name(version), "MANIFEST.json", "SHA256SUMS"])
        got = sorted(p.name for p in folder.iterdir())
        if got != want:
            raise Refused(f"published assets {got} differ from {want}")
        digest, manifest = archive.verify_assets(folder, version)
        if digest != approved_sha256 or manifest["commit"] != commit:
            raise Refused("the published archive is not the approved bytes at the approved commit")
        _read(gh, ["release", "verify", tag, "--repo", repo], f"the signature of {tag}")
        for name in want:
            _read(gh, ["release", "verify-asset", tag, str(folder / name), "--repo", repo],
                  f"the signature of {name}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-version").add_argument("--tag")
    sub.add_parser("check-workflows")
    sub.add_parser("version")
    sub.add_parser("archive-name")
    sub.add_parser("build").add_argument("--out", required=True)
    verify = sub.add_parser("verify-assets")
    verify.add_argument("--assets", required=True)
    extract = sub.add_parser("extract")
    extract.add_argument("--assets", required=True)
    extract.add_argument("--dest", required=True)
    for name in ("preflight", "stage", "publish", "verify-published"):
        p = sub.add_parser(name)
        p.add_argument("--version", required=True)
        p.add_argument("--repo", required=True)
        p.add_argument("--commit", required=True)
        p.add_argument("--assets")
        p.add_argument("--event", default="")
        p.add_argument("--ref", default="")
        p.add_argument("--approved-sha256", default="")
        p.add_argument("--release-id", default="")
        p.add_argument("--download-to")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if args.cmd == "check-version":
            errors = versions.check_versions(root, args.tag)
            if errors:
                raise Refused("; ".join(errors))
            print("versions agree:", versions.read_versions(root)["pyproject.toml"])
        elif args.cmd == "version":
            print(versions.read_versions(root)["pyproject.toml"])
        elif args.cmd == "archive-name":
            print(archive.archive_name(versions.read_versions(root)["pyproject.toml"]))
        elif args.cmd == "check-workflows":
            errors = workflows.check_all(root)
            if errors:
                raise Refused("\n".join(errors))
            print("workflow policy ok")
        elif args.cmd == "build":
            version = versions.read_versions(root)["pyproject.toml"]
            manifest = archive.build(root, Path(args.out), version)
            print(f"built {manifest['archive']['name']} from {manifest['commit']}")
        elif args.cmd in ("verify-assets", "extract"):
            version = versions.read_versions(root)["pyproject.toml"]
            digest, _m = archive.verify_assets(Path(args.assets), version)
            if args.cmd == "extract":
                print(archive.extract(Path(args.assets) / archive.archive_name(version), Path(args.dest)))
            else:
                print(f"assets verified; archive sha256 {digest}")
        elif args.cmd == "verify-published":
            keep = Path(args.download_to) if args.download_to else None
            verify_published(args.version, args.repo, args.approved_sha256, args.commit, real_gh, keep)
            print(f"v{args.version} verified: approved bytes, private, immutable, signed, tag at {args.commit}")
        else:
            common = (root, args.version, Path(args.assets), args.event, args.ref, args.repo, args.commit)
            if args.cmd == "preflight":
                digest, _m = preflight(*common, real_gh)
                mode = "approved publication" if args.approved_sha256 else "rehearsal; nothing is published"
                print(f"preflight ok ({mode}); archive sha256 {digest}")
            else:
                if args.cmd == "stage":
                    prints = stage(*common, args.approved_sha256, real_gh, lock_check_gh)
                else:
                    prints = publish(*common, args.approved_sha256, args.release_id, real_gh, lock_check_gh)
                print(f"{args.cmd} v{args.version} ok; fingerprints:")
                print(json.dumps(prints, indent=2, sort_keys=True))
                print(f"release_id={prints['release_id']}")
    except (Refused, ValueError, archive.ArchiveError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
