#!/usr/bin/env python
"""Source-checkout compatibility entry point for agent-bus."""

from agent_bus._legacy import PROTOCOL_VERSION, _setup_targets, main


if __name__ == "__main__":
    main()
