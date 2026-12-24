"""Version consistency: pyproject, package, changelog and tag must name one SemVer release."""

import re
import tomllib
from pathlib import Path

SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
PENDING = re.compile(r"^## \[Unreleased\]\s*$", re.MULTILINE)
HEADING = re.compile(r"^## \[([^\]]+)\] - (Unreleased|\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)


def parse(version: str) -> tuple[int, int, int]:
    if not SEMVER.fullmatch(version):
        raise ValueError(f"{version!r} is not a stable MAJOR.MINOR.PATCH version")
    return tuple(int(part) for part in version.split("."))


def changelog_sections(text: str) -> list[tuple[str, str, str]]:
    """(version, date or 'Unreleased', body) from newest to oldest; pending notes are excluded."""
    pending = PENDING.search(text)
    if pending:
        # Pending changes belong to no release; they must not leak into a release entry.
        end = text.find("\n## [", pending.end())
        text = text[: pending.start()] + (text[end + 1 :] if end != -1 else "")
    found = list(HEADING.finditer(text))
    return [
        (m.group(1), m.group(2), text[m.end() : found[i + 1].start() if i + 1 < len(found) else None])
        for i, m in enumerate(found)
    ]


def read_versions(root: Path) -> dict[str, str]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    init = re.search(
        r'^__version__ = "([^"]+)"$', (root / "lecture_atlas/__init__.py").read_text(), re.MULTILINE
    )
    return {"pyproject.toml": pyproject, "lecture_atlas/__init__.py": init.group(1) if init else ""}


def _bump_errors(old: str, new: str, body: str) -> list[str]:
    old_v, new_v = parse(old), parse(new)
    if new_v <= old_v:
        return [f"{new} must be greater than the previous release {old}"]
    errors = []
    heads = {h.strip().lower() for h in re.findall(r"^### (.+)$", body, re.MULTILINE)}
    breaking = "breaking" in heads
    # Before 1.0 a flagged break is a minor bump; after 1.0 it is a major bump.
    if breaking and new_v[0] == old_v[0] and (old_v[0] >= 1 or new_v[1] == old_v[1]):
        need = "major" if old_v[0] >= 1 else "minor"
        errors.append(f"{new} lists Breaking changes, which need a {need} bump from {old}")
    if "added" in heads and new_v[:2] == old_v[:2]:
        errors.append(f"{new} lists Added features, which need a minor bump from {old}")
    return errors


def check_versions(root: Path, tag: str | None = None) -> list[str]:
    errors = []
    versions = read_versions(root)
    if len(set(versions.values())) != 1:
        errors.append(f"version fields disagree: {versions}")
    version = versions["pyproject.toml"]
    try:
        parse(version)
    except ValueError as error:
        return errors + [str(error)]
    sections = changelog_sections((root / "CHANGELOG.md").read_text())
    names = [s[0] for s in sections]
    if version not in names:
        errors.append(f"CHANGELOG.md has no entry for {version}")
    elif names[0] != version:
        errors.append(f"newest CHANGELOG.md entry is {names[0]}, not {version}")
    try:
        parsed = [parse(n) for n in names]
        if parsed != sorted(parsed, reverse=True) or len(set(parsed)) != len(parsed):
            errors.append("CHANGELOG.md entries are not strictly newest first")
    except ValueError as error:
        errors.append(str(error))
    if not errors and len(sections) > 1:
        errors += _bump_errors(sections[1][0], version, sections[0][2])
    if tag is not None and tag != f"v{version}":
        errors.append(f"tag {tag!r} does not match version {version}")
    return errors


def release_notes(root: Path, version: str) -> str:
    for name, _date, body in changelog_sections((root / "CHANGELOG.md").read_text()):
        if name == version:
            return body.strip() + "\n"
    raise ValueError(f"CHANGELOG.md has no entry for {version}")


def release_date(root: Path, version: str) -> str:
    for name, date, _body in changelog_sections((root / "CHANGELOG.md").read_text()):
        if name == version:
            return date
    raise ValueError(f"CHANGELOG.md has no entry for {version}")
