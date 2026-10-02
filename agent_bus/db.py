"""Database and schema compatibility surface."""

from ._legacy import connect, resolve_db

__all__ = ["connect", "resolve_db"]
