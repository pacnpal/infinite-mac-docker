#!/usr/bin/env python3
"""No-download regression tests for import stamp/output recovery.

Run with: python3 docker/tests/test-import-recovery.py
Wrangler and external build/import commands are stubs; only the real shell
importer and server status entry point execute against temporary folders.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request

DOCKER = Path(__file__).resolve().parents[1]
BUILD_KEY = "S D systems=classic C cdroms=none"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ImportRecovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="infinite-mac-import-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = self.root / "app"
        self.src = self.app / "src"
        self.data = self.root / "data"
        self.work = self.data / "work"
        self.repo = self.work / "repo"
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.log = self.root / "calls.log"
        self.config = self.work / "build/infinite_mac/wrangler.json"
        self.saved = self.data / "state/saved-sentinel"
        self.log.touch()
        self.home.mkdir()
        self.bin.mkdir()
        self.env = dict(os.environ, APP_DIR=str(self.app), DATA_DIR=str(self.data),
                        HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                        INFINITE_MAC_SYSTEMS="classic", INFINITE_MAC_CDROMS="none",
                        INFINITE_MAC_KEEP_DOWNLOADS="true", STUB_LOG=str(self.log),
                        STUB_NO_CONFIG="0", INFINITE_MAC_IMPORT="all")
        write(self.src / ".source-hash", "S\n")
        write(self.src / ".disks-hash", "D\n")
        write(self.src / ".cdroms-hash", "C\n")
        write(self.work / "disks-imported", "D systems=classic\n")
        write(self.work / "cdroms-imported", "C cdroms=none\n")
        write(self.work / "built-from", BUILD_KEY + "\n")
        write(self.repo / "src/Data/CD-ROMs.json", "{}\n")
        write(self.repo / "src/Data/Library-index.json", "{}\n")
        write(self.src / "Images/fixture", "image")
        write(self.saved, "keep")
        write(self.app / "baked/build/infinite_mac/wrangler.json", "{}\n")
        (self.src / "docker").mkdir()
        shutil.copyfile(DOCKER / "import.sh", self.src / "docker/import.sh")
        # The disposable repo already contains the retained generated catalogs.
        self.stub("rsync", 'printf "rsync\\n" >> "$STUB_LOG"\n')
        # Any importer invocation is a failure: this test must not download.
        self.stub("uv", 'printf "uv %s\\n" "$*" >> "$STUB_LOG"\nexit 42\n')
        self.stub("python3", 'printf "gc\\n" >> "$STUB_LOG"\n')
        self.stub("npx", '''printf "npx %s\\n" "$*" >> "$STUB_LOG"
mkdir -p build/infinite_mac
if [ "$STUB_NO_CONFIG" = 0 ]; then
    printf '{}\\n' > build/infinite_mac/wrangler.json
fi
''')
        self.stub("wrangler", '''printf "wrangler %s\\n" "$*" >> "$STUB_LOG"
echo "Ready on fixture"
exec sleep 60
''')

    def stub(self, name, body):
        target = self.bin / name
        write(target, "#!/bin/sh\nset -eu\n" + body)
        target.chmod(0o755)

    def run_import(self):
        return subprocess.run(["sh", str(DOCKER / "import.sh")], env=self.env,
                              text=True, capture_output=True, timeout=15)

    def assert_unchanged_inputs(self):
        self.assertEqual((self.work / "disks-imported").read_text(), "D systems=classic\n")
        self.assertEqual((self.work / "cdroms-imported").read_text(), "C cdroms=none\n")
        self.assertEqual(self.saved.read_text(), "keep")
        self.assertNotIn("uv ", self.log.read_text())

    def test_rebuild_missing_output_from_retained_imports(self):
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.config.is_file())
        self.assertIn("==> Build ready", result.stdout)
        self.assertNotIn("==> Up to date", result.stdout)
        self.assertEqual(self.log.read_text().splitlines(), ["rsync", "npx vp build", "gc"])
        self.assertEqual((self.work / "built-from").read_text().strip(), BUILD_KEY)
        self.assert_unchanged_inputs()

    def test_valid_output_is_reused(self):
        write(self.config, "{}\n")
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("==> Up to date", result.stdout)
        self.assertEqual(self.log.read_text(), "")
        self.assert_unchanged_inputs()

    def test_rebuild_partial_output(self):
        write(self.work / "build/partial", "incomplete")
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.config.is_file())
        self.assert_unchanged_inputs()

    def test_no_config_is_failure_without_replacing_previous_build(self):
        write(self.config, '{"old": true}\n')
        write(self.work / "built-from", "old-source D systems=classic C cdroms=none\n")
        self.env["STUB_NO_CONFIG"] = "1"
        result = self.run_import()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("==> Build ready", result.stdout)
        self.assertEqual(self.config.read_text(), '{"old": true}\n')
        self.assertTrue((self.work / "built-from").read_text().startswith("old-source "))
        self.assert_unchanged_inputs()

    def start_server_and_get_status(self, expected_phase, expected_build):
        if shutil.which("node") is None:
            self.skipTest("Node is required for the server status check")
        port, wrangler_port = free_port(), free_port()
        while wrangler_port == port:
            wrangler_port = free_port()
        env = dict(self.env, PORT=str(port), WRANGLER_PORT=str(wrangler_port))
        with (self.root / "server.log").open("w+") as log:
            server = subprocess.Popen(["node", str(DOCKER / "server.mjs")], env=env,
                                      stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 12
                last = None
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/_import.json", timeout=1
                        ) as response:
                            last = json.load(response)
                        if last["phase"] == expected_phase and last["activeBuild"] == expected_build:
                            break
                    except (OSError, ValueError):
                        pass
                    if server.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(last)
                self.assertEqual((last["phase"], last["activeBuild"]),
                                 (expected_phase, expected_build))
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
        self.assert_unchanged_inputs()

    def test_server_switches_to_recovered_full_build(self):
        self.start_server_and_get_status("done", "full")
        self.assertTrue(self.config.is_file())
        calls = self.log.read_text()
        self.assertIn(str(self.app / "baked/build/infinite_mac/wrangler.json"), calls)
        self.assertIn(str(self.config), calls)
        self.assertEqual(calls.count("npx vp build"), 1)

    def test_server_disabled_does_not_rebuild(self):
        self.env["INFINITE_MAC_IMPORT"] = "none"
        self.start_server_and_get_status("disabled", "baked")
        self.assertFalse(self.config.exists())
        self.assertNotIn("npx", self.log.read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
