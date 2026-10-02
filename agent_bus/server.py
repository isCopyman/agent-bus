"""HTTP client/server compatibility surface."""

from ._legacy import cmd_client_config, cmd_doctor, cmd_serve

__all__ = ["cmd_client_config", "cmd_doctor", "cmd_serve"]
