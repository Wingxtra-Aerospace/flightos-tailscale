import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import main  # noqa: E402  pylint: disable=wrong-import-position

RUNNING_STATUS: Dict[str, Any] = {
    "BackendState": "Running",
    "AuthURL": "",
    "TailscaleIPs": ["100.101.102.103", "fd7a:115c:a1e0::1"],
    "Version": "1.106.4-t0123456",
    "Self": {"HostName": "wx-spider-001", "DNSName": "wx-spider-001.tail1234.ts.net.", "UserID": 42},
    "User": {"42": {"LoginName": "ops@example.com"}},
    "CurrentTailnet": {"Name": "example.com"},
    "Peer": {"a": {"Online": True}, "b": {"Online": False}, "c": {"Online": True}},
    "Health": [],
}


class CommandTest(unittest.TestCase):
    def test_tailscaled_uses_the_persistent_state_dir(self) -> None:
        command = main.tailscaled_command({"tun": "tailscale0", "port": 41641})
        self.assertEqual(command[0], "tailscaled")
        self.assertIn(f"--statedir={main.STATE_DIR}", command)
        self.assertIn("--tun=tailscale0", command)
        self.assertIn("--port=41641", command)

    def test_up_keeps_dns_and_names_the_device(self) -> None:
        self.assertEqual(
            main.up_command("wx-spider-001"), ["up", "--reset", "--accept-dns=false", "--hostname=wx-spider-001"]
        )
        self.assertNotIn("--hostname=", " ".join(main.up_command("")))

    def test_up_reads_the_auth_key_from_a_file(self) -> None:
        key_file = Path("/var/lib/tailscale/.authkey-x")
        command = main.up_command("", key_file)
        self.assertIn(f"--auth-key=file:{key_file}", command)
        self.assertIn(f"--timeout={main.LOGIN_TIMEOUT}", command)


class OptionsTest(unittest.TestCase):
    def test_options_file_overrides_the_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            options_file = Path(directory) / "options.json"
            with mock.patch.object(main, "OPTIONS_FILE", options_file):
                self.assertEqual(main.load_options(), main.DEFAULT_OPTIONS)
                options_file.write_text(json.dumps({"tun": "userspace-networking", "port": 41642}))
                self.assertEqual(main.load_options(), {"tun": "userspace-networking", "port": 41642})


class SummaryTest(unittest.TestCase):
    def test_running_node(self) -> None:
        summary = main.summarize(RUNNING_STATUS)
        self.assertTrue(summary["running"])
        self.assertTrue(summary["signed_in"])
        self.assertEqual(summary["state"], "Connected")
        self.assertEqual(summary["dns_name"], "wx-spider-001.tail1234.ts.net")
        self.assertEqual(summary["user"], "ops@example.com")
        self.assertEqual(summary["tailnet"], "example.com")
        self.assertEqual(summary["peers_online"], 2)
        self.assertEqual(summary["version"], "1.106.4")

    def test_logged_out_node_offers_the_login_link(self) -> None:
        summary = main.summarize({"BackendState": "NeedsLogin", "AuthURL": "https://login.tailscale.com/a/abc"})
        self.assertFalse(summary["signed_in"])
        self.assertEqual(summary["state"], "Not signed in")
        self.assertEqual(summary["auth_url"], "https://login.tailscale.com/a/abc")

    def test_daemon_down(self) -> None:
        summary = main.summarize(None)
        self.assertFalse(summary["running"])
        self.assertFalse(summary["signed_in"])


class AuthKeyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.directory.cleanup)
        patcher = mock.patch.object(main, "STATE_DIR", Path(self.directory.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls: List[List[str]] = []
        self.key_contents: List[str] = []

    def fake_tailscale(self, returncode: int, stderr: str = "") -> Any:
        def run(args: List[str], timeout: float = 15) -> "subprocess.CompletedProcess[str]":
            self.calls.append(args)
            key_path = next(arg for arg in args if arg.startswith("--auth-key=file:")).split("file:", 1)[1]
            self.key_contents.append(Path(key_path).read_text())
            return subprocess.CompletedProcess(args, returncode, "", stderr)

        return run

    def test_key_is_passed_by_file_and_deleted(self) -> None:
        with mock.patch.object(main, "run_tailscale", self.fake_tailscale(0)):
            self.assertEqual(main.login_with_key("wx-1", "tskey-auth-secret"), "")
        self.assertEqual(self.key_contents, ["tskey-auth-secret"])
        self.assertNotIn("tskey-auth-secret", " ".join(self.calls[0]))
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])

    def test_errors_never_echo_the_key(self) -> None:
        with mock.patch.object(main, "run_tailscale", self.fake_tailscale(1, "invalid key tskey-auth-secret\n")):
            error = main.login_with_key("", "tskey-auth-secret")
        self.assertNotIn("tskey-auth-secret", error)
        self.assertIn("invalid key", error)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [])


class HostnameTest(unittest.TestCase):
    def test_accepts_dns_labels_only(self) -> None:
        for name in ("wx-spider-001", "drone7", "A"):
            self.assertTrue(main.HOSTNAME_PATTERN.match(name), name)
        for name in ("-drone", "drone-", "wx_spider", "wx spider", "a" * 64, "drone.local"):
            self.assertFalse(main.HOSTNAME_PATTERN.match(name), name)


if __name__ == "__main__":
    unittest.main()
