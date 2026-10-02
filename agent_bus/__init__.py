"""Agent-bus package."""

from .db import SCHEMA_VERSION

VERSION = "0.6.0"
PROTOCOL_VERSION = 6

__all__ = ["PROTOCOL_VERSION", "SCHEMA_VERSION", "VERSION"]
