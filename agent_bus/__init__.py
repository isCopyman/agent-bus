"""Agent-bus package."""

from .db import SCHEMA_VERSION

VERSION = "0.5.0"
PROTOCOL_VERSION = 5

__all__ = ["PROTOCOL_VERSION", "SCHEMA_VERSION", "VERSION"]
