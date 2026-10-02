"""Agent-bus package."""

from .db import SCHEMA_VERSION

VERSION = "0.7.0"
PROTOCOL_VERSION = 7

__all__ = ["PROTOCOL_VERSION", "SCHEMA_VERSION", "VERSION"]
