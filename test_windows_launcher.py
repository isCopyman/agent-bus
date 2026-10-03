"""Synthetic launcher tests: never open the user's database or start their daemon."""
import importlib.util
from pathlib import Path
import socket
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "worker", Path(__file__).parent / "scripts" / "windows_bus_worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class WindowsLauncherTests(unittest.TestCase):
    def test_missing_existing_data_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(FileNotFoundError):
                worker.server_arguments(root, 7777)
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_missing_token_fails_without_creating_one(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "bus.db").touch()
            with self.assertRaises(FileNotFoundError):
                worker.server_arguments(root, 7777)
            self.assertFalse((Path(root) / "token").exists())

    def test_missing_admin_token_fails_without_creating_one(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "bus.db").touch()
            (Path(root) / "token").write_text("synthetic-network-secret")
            with self.assertRaises(FileNotFoundError):
                worker.server_arguments(root, 7777)
            self.assertFalse((Path(root) / "admin-token").exists())

    def test_arguments_preserve_spaces_and_do_not_embed_token(self):
        with tempfile.TemporaryDirectory(prefix="bus test ") as root:
            (Path(root) / "bus.db").touch()
            (Path(root) / "token").write_text("synthetic-secret")
            (Path(root) / "admin-token").write_text("synthetic-admin-secret")
            args = worker.server_arguments(root, 7777)
            self.assertEqual(args[args.index("--listen")+1], "127.0.0.1")
            self.assertEqual(args[args.index("--db")+1], str(Path(root).resolve()/"bus.db"))
            self.assertNotIn("synthetic-secret", " ".join(args))
            self.assertNotIn("synthetic-admin-secret", " ".join(args))

    def test_occupied_port_refuses_second_daemon(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            with self.assertRaisesRegex(RuntimeError, "occupied"):
                worker.ensure_port_free(server.getsockname()[1])


if __name__ == "__main__":
    unittest.main()
