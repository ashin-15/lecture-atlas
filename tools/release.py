#!/usr/bin/env python3
"""Release tooling: guard, publish and verify the exact archive bytes that were tested.

Nothing here publishes unless `publish` is given the sha256 of the tested archive,
every guard passes and the caller is an approved manual run. Every GitHub call goes
through `gh`, so tests substitute a recording stand-in.
"""

import argparse
import json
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


class Refused(Exception):
    pass


def real_gh(args, cwd=None):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, cwd=cwd)
    return result.returncode, result.stdout, result.stderr


def tag_exists(gh, repo: str, tag: str) -> bool:
    """True if the tag ref exists, even with its release deleted; unverifiable counts as refusal."""
    code, _out, err = gh(["api", f"repos/{repo}/git/ref/tags/{tag}"])
    if code == 0:
        return True
    if "404" in err or "Not Found" in err:
        return False
    raise Refused(f"cannot verify that {tag} is unused: {err.strip() or 'gh failed'}")


def preflight(root: Path, version: str, assets: Path, event: str, ref: str, repo: str, gh) -> tuple[str, dict]:
    """Read-only guards, in order; returns the archive sha256 and manifest."""
    if event != "workflow_dispatch":
        raise Refused(f"event {event!r} is not a manual release run")
    if ref != "refs/heads/main":
        raise Refused(f"ref {ref!r} is not refs/heads/main")
    errors = versions.check_versions(root, tag=f"v{version}")
    if errors:
        raise Refused("; ".join(errors))
    try:
        digest, manifest = archive.verify_assets(assets, version)
    except (archive.ArchiveError, OSError, ValueError) as error:
        raise Refused(f"release assets are not publishable: {error}") from error
    errors = workflows.check_all(root)
    if errors:
        raise Refused("workflow policy: " + "; ".join(errors))
    if tag_exists(gh, repo, f"v{version}"):
        raise Refused(f"tag v{version} already exists and tags are never moved or reused")
    return digest, manifest


def publish(root, version, assets, event, ref, repo, approved_sha256, immutability_confirmed, gh):
    digest, manifest = preflight(root, version, assets, event, ref, repo, gh)
    if not SHA256.fullmatch(approved_sha256 or ""):
        raise Refused("publication needs the approved archive sha256 from a rehearsal run")
    if approved_sha256 != digest:
        raise Refused(f"approved sha256 {approved_sha256} is not the tested archive {digest}")
    if not immutability_confirmed:
        raise Refused("immutable releases have not been confirmed as enabled for this repository")
    if versions.release_date(root, version) == "Unreleased":
        raise Refused("the CHANGELOG.md entry still says Unreleased")
    tag = f"v{version}"
    names = [str(assets / n) for n in (archive.archive_name(version), "MANIFEST.json", "SHA256SUMS")]
    with tempfile.TemporaryDirectory() as tmp:
        notes = Path(tmp) / "notes.md"
        notes.write_text(versions.release_notes(root, version))
        # Draft first: assets attach while the tag does not exist, then publishing locks both.
        steps = [
            ["release", "create", tag, *names, "--repo", repo, "--draft", "--title", tag,
             "--target", manifest["commit"], "--notes-file", str(notes)],
            ["release", "edit", tag, "--repo", repo, "--draft=false"],
        ]
        for step in steps:
            code, _out, err = gh(step)
            if code:
                raise Refused(f"gh {step[0]} {step[1]} failed: {err.strip()}")
    verify_published(version, repo, digest, manifest["commit"], gh)
    return digest


def verify_published(version: str, repo: str, approved_sha256: str, commit: str, gh) -> None:
    """Re-download every attachment and compare with SHA256SUMS, the approval and the commit."""
    tag = f"v{version}"
    code, out, err = gh(["api", f"repos/{repo}/releases/tags/{tag}"])
    if code:
        raise Refused(f"cannot read published release {tag}: {err.strip()}")
    release = json.loads(out)
    if release.get("draft") or not release.get("immutable"):
        raise Refused(f"{tag} is not a published immutable release")
    code, out, err = gh(["api", f"repos/{repo}/git/ref/tags/{tag}"])
    if code or json.loads(out)["object"]["sha"] != commit:
        raise Refused(f"tag {tag} does not point at the tested commit {commit}")
    with tempfile.TemporaryDirectory() as tmp:
        code, _out, err = gh(["release", "download", tag, "--repo", repo, "--dir", tmp])
        if code:
            raise Refused(f"cannot download {tag}: {err.strip()}")
        got = sorted(p.name for p in Path(tmp).iterdir())
        want = sorted([archive.archive_name(version), "MANIFEST.json", "SHA256SUMS"])
        if got != want:
            raise Refused(f"published assets {got} differ from {want}")
        digest, _manifest = archive.verify_assets(Path(tmp), version)
        if digest != approved_sha256:
            raise Refused("the published archive is not the approved bytes")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-version").add_argument("--tag")
    sub.add_parser("check-workflows")
    build = sub.add_parser("build")
    build.add_argument("--out", required=True)
    verify = sub.add_parser("verify-assets")
    verify.add_argument("--assets", required=True)
    extract = sub.add_parser("extract")
    extract.add_argument("--assets", required=True)
    extract.add_argument("--dest", required=True)
    for name in ("preflight", "publish", "verify-published"):
        p = sub.add_parser(name)
        p.add_argument("--version", required=True)
        p.add_argument("--repo", required=True)
        p.add_argument("--assets")
        p.add_argument("--event", default="")
        p.add_argument("--ref", default="")
        p.add_argument("--approved-sha256", default="")
        p.add_argument("--commit", default="")
        p.add_argument("--immutability-confirmed", action="store_true")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent.parent
    try:
        if args.cmd == "check-version":
            errors = versions.check_versions(root, args.tag)
            if errors:
                raise Refused("; ".join(errors))
            print("versions agree:", versions.read_versions(root)["pyproject.toml"])
        elif args.cmd == "check-workflows":
            errors = workflows.check_all(root)
            if errors:
                raise Refused("\n".join(errors))
            print("workflow policy ok")
        elif args.cmd == "build":
            version = versions.read_versions(root)["pyproject.toml"]
            manifest = archive.build(root, Path(args.out), version)
            print(f"built {archive.archive_name(version)} from {manifest['commit']}")
        elif args.cmd in ("verify-assets", "extract"):
            version = versions.read_versions(root)["pyproject.toml"]
            digest, _m = archive.verify_assets(Path(args.assets), version)
            if args.cmd == "extract":
                top = archive.extract(Path(args.assets) / archive.archive_name(version), Path(args.dest))
                print(top)
            else:
                print(f"assets verified; archive sha256 {digest}")
        elif args.cmd == "verify-published":
            verify_published(args.version, args.repo, args.approved_sha256, args.commit, real_gh)
            print(f"v{args.version} verified: approved bytes, immutable, tag at {args.commit}")
        else:
            assets = Path(args.assets)
            if args.cmd == "preflight":
                digest, _m = preflight(root, args.version, assets, args.event, args.ref, args.repo, real_gh)
                mode = "approved publication" if args.approved_sha256 else "rehearsal; nothing is published"
                print(f"preflight ok ({mode}); archive sha256 {digest}")
            else:
                digest = publish(root, args.version, assets, args.event, args.ref, args.repo,
                                 args.approved_sha256, args.immutability_confirmed, real_gh)
                print(f"published v{args.version}; sha256 {digest}")
    except (Refused, ValueError, archive.ArchiveError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
