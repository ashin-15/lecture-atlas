"""Lecture Atlas offline desktop core."""

__all__ = ["__version__", "DATA_FORMAT"]
__version__ = "0.1.0"
# Version of the library database layout. Raise it only for a change an older release cannot read.
# The installer reads it, with the database's own recorded format, to refuse an unsafe rollback.
DATA_FORMAT = 1
