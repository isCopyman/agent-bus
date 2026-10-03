"""Agent-bus package."""

from .db import SCHEMA_VERSION

VERSION = "0.8.1"
PROTOCOL_VERSION = 8

__all__ = ["PROTOCOL_VERSION", "SCHEMA_VERSION", "VERSION"]
