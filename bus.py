#!/usr/bin/env python
"""Source-checkout compatibility entry point for agent-bus."""

from agent_bus import PROTOCOL_VERSION
from agent_bus.setup import _setup_targets
from agent_bus.cli import main


if __name__ == "__main__":
    main()
