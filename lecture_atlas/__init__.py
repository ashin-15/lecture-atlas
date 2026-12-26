"""Lecture Atlas offline desktop core."""

__all__ = ["__version__", "DATA_FORMAT"]
__version__ = "0.3.1"
# Newest library format this release reads. Raise it only for a change an older release cannot read.
# A library records 2 only once it holds an Opus replay copy, so until then an older release still
# opens it. The installer compares both numbers to refuse an unsafe rollback.
DATA_FORMAT = 2
