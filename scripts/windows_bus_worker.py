"""Windowless Task Scheduler entry point; never spawn this from an agent directly."""
import argparse
from pathlib import Path
import socket
import sys
import traceback


def server_arguments(data_dir, port):
    root = Path(data_dir).resolve()
    for name in ("bus.db", "token", "admin-token"):
        if not (root / name).is_file():
            raise FileNotFoundError(f"Existing {name} required in {root}")
    return ["bus", "serve", "--db", str(root / "bus.db"),
            "--listen", "127.0.0.1", "--port", str(port),
            "--token-file", str(root / "token"),
            "--admin-token-file", str(root / "admin-token")]


def ensure_port_free(port):
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(f"Port {port} is occupied; refusing a second daemon")


def run(data_dir, port):
    args = server_arguments(data_dir, port)
    # Task Scheduler also uses IgnoreNew. Do not adopt or terminate an external daemon.
    ensure_port_free(port)
    from agent_bus.cli import main
    sys.argv = args
    main()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--port", type=int, default=7777)
    options = parser.parse_args()
    # pythonw has no console streams. The installed CLI requires usable UTF-8 streams.
    log_path = Path(options.data_dir) / "windows-background.log"
    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        sys.stdout = sys.stderr = log
        try:
            run(options.data_dir, options.port)
        except SystemExit:
            raise
        except Exception:
            traceback.print_exc()
            sys.exit(1)
