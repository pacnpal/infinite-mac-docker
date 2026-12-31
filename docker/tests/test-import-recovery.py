#!/usr/bin/env python3
"""No-download regression tests for import stamp/output recovery.

Run with: python3 docker/tests/test-import-recovery.py
Wrangler and external build/import commands are stubs; the real shell
importer, server status entry point, and optional real GC execute only against
temporary folders.
"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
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
        self.stub("wrangler", '''case "$*" in
    *"$DATA_DIR/work/build/infinite_mac/wrangler.json"*) sleep 0.3 ;;
esac
printf "wrangler %s\\n" "$*" >> "$STUB_LOG"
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
        self.assertEqual((self.work / "cdroms-imported").read_text(),
                         "C cdroms=" + self.env["INFINITE_MAC_CDROMS"] + "\n")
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

    def prepare_cdrom_restore(self, enabled=True, catalog_present=False, stamp_current=True):
        # Real GC sees one retained disk chunk and a tiny synthetic media file.
        # Both remain inside this test's temporary directory.
        choice = "all" if enabled else "none"
        self.env["INFINITE_MAC_CDROMS"] = choice
        self.cdrom_key = "C cdroms=" + choice
        self.build_key = "S D systems=classic " + self.cdrom_key
        write(self.work / "cdroms-imported",
              (self.cdrom_key if stamp_current else "old") + "\n")
        write(self.work / "built-from", self.build_key + "\n")
        self.catalog = self.repo / "src/Data/CD-ROMs.json"
        self.media = self.repo / ("CD-ROMs/build/media/" + "a" * 64 + ".media")
        write(self.media, "synthetic retained media")
        write(self.repo / "src/Data/fixture.dsk.json",
              json.dumps({"chunks": ["b" * 32]}))
        self.catalog_text = json.dumps({"fixture": "media/" + "a" * 64 + ".media"})
        if catalog_present:
            write(self.catalog, self.catalog_text)
        else:
            self.catalog.unlink()
        shutil.copyfile(DOCKER / "gc.py", self.src / "docker/gc.py")
        self.stub("python3", 'printf "gc\\n" >> "$STUB_LOG"\n'
                  + "exec " + shlex.quote(sys.executable) + ' "$@"\n')
        self.env["STUB_CDROM_CATALOG"] = self.catalog_text
        # Model only the actual importer's empty placeholder and successful
        # import output. No network access or real media import.
        self.stub("uv", """printf "uv %s\\n" "$*" >> "$STUB_LOG"
case "$*" in
    "run scripts/import-cd-roms.py placeholder --keep-media")
        printf '{}\\n' > src/Data/CD-ROMs.json ;;
    "run scripts/import-cd-roms.py --keep-media")
        printf '%s' "$STUB_CDROM_CATALOG" > src/Data/CD-ROMs.json ;;
    *) exit 42 ;;
esac
""")

    def test_missing_enabled_catalog_does_not_replace_it_with_placeholder(self):
        self.prepare_cdrom_restore()
        result = self.run_import()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("CD-ROMs.json", result.stderr)
        self.assertNotIn("==> Build ready", result.stdout)
        self.assertFalse(self.catalog.exists())
        self.assertFalse(self.config.exists())
        self.assertEqual(self.log.read_text(), "")
        self.assertEqual(self.media.read_text(), "synthetic retained media")
        self.assertEqual((self.work / "cdroms-imported").read_text().strip(), self.cdrom_key)
        self.assertEqual((self.work / "built-from").read_text().strip(), self.build_key)
        self.assertEqual(self.saved.read_text(), "keep")

    def test_missing_enabled_catalog_preserves_previous_build_on_source_change(self):
        self.prepare_cdrom_restore()
        write(self.config, '{"old": true}\n')
        write(self.work / "built-from", "old-source D systems=classic C cdroms=all\n")
        result = self.run_import()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.config.read_text(), '{"old": true}\n')
        self.assertFalse(self.catalog.exists())
        self.assertTrue(self.media.is_file())
        self.assertEqual(self.log.read_text(), "")

    def test_retained_enabled_catalog_rebuilds_and_preserves_media(self):
        self.prepare_cdrom_restore(catalog_present=True)
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.config.is_file())
        self.assertEqual(self.catalog.read_text(), self.catalog_text)
        self.assertEqual(self.media.read_text(), "synthetic retained media")
        self.assertEqual(self.log.read_text().splitlines(), ["rsync", "npx vp build", "gc"])

    def test_missing_disabled_catalog_uses_placeholder_without_import(self):
        self.prepare_cdrom_restore(enabled=False)
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.config.is_file())
        self.assertEqual(json.loads(self.catalog.read_text()), {})
        self.assertEqual(self.log.read_text().splitlines(), [
            "rsync", "uv run scripts/import-cd-roms.py placeholder --keep-media",
            "npx vp build", "gc"])

    def test_missing_enabled_catalog_with_stale_stamp_imports_normally(self):
        self.prepare_cdrom_restore(stamp_current=False)
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.config.is_file())
        self.assertEqual(self.catalog.read_text(), self.catalog_text)
        self.assertTrue(self.media.is_file())
        self.assertEqual((self.work / "cdroms-imported").read_text().strip(), self.cdrom_key)
        self.assertIn("uv run scripts/import-cd-roms.py --keep-media", self.log.read_text())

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
                        # The status is updated when the child is spawned, not
                        # when the child has actually executed its command.
                        launched = expected_build != "full" or str(self.config) in self.log.read_text()
                        if (last["phase"], last["activeBuild"]) == (expected_phase, expected_build) and launched:
                            break
                    except (OSError, ValueError):
                        pass
                    if server.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(last)
                self.assertEqual((last["phase"], last["activeBuild"]),
                                 (expected_phase, expected_build))
                if expected_build == "full":
                    self.assertIn(str(self.config), self.log.read_text())
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
        self.assert_unchanged_inputs()

    def test_server_reports_failed_without_promoting_missing_enabled_catalog(self):
        self.prepare_cdrom_restore()
        self.start_server_and_get_status("failed", "baked")
        self.assertFalse(self.config.exists())
        self.assertFalse(self.catalog.exists())
        self.assertTrue(self.media.is_file())
        self.assertNotIn("npx", self.log.read_text())
        self.assertNotIn("gc", self.log.read_text())

    def test_current_full_build_without_catalog_keeps_existing_output(self):
        self.prepare_cdrom_restore()
        write(self.config, '{"existing": true}\n')
        result = self.run_import()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("==> Up to date", result.stdout)
        self.assertEqual(self.config.read_text(), '{"existing": true}\n')
        self.assertTrue(self.media.is_file())
        self.assertFalse(self.catalog.exists())
        self.assertEqual(self.log.read_text(), "")

    def test_server_switches_to_recovered_full_build(self):
        self.start_server_and_get_status("done", "full")
        self.assertTrue(self.config.is_file())
        calls = self.log.read_text()
        self.assertIn(str(self.app / "baked/build/infinite_mac/wrangler.json"), calls)
        self.assertIn(str(self.config), calls)
        self.assertEqual(calls.count("npx vp build"), 1)

    # Serve a tiny real HTTP response through the proxy. The full worker
    # refuses to start if its fixture dependency is missing.
    def install_http_wrangler(self, *, full_worker=False):
        script = self.root / "wrangler_fixture.py"
        write(script, """import http.server
import os
from pathlib import Path
import sys
import json

config = Path(sys.argv[sys.argv.index("--config") + 1])
with open(os.environ["STUB_LOG"], "a") as log:
    log.write("wrangler " + " ".join(sys.argv[1:]) + "\\n")
full = config == Path(os.environ["DATA_DIR"]) / "work/build/infinite_mac/wrangler.json"
fail_once = os.environ.get("STUB_FULL_FAIL_ONCE")
if full and fail_once and not Path(fail_once).exists():
    Path(fail_once).write_text("failed once")
    sys.exit(1)
if full and not (config.parent / json.loads(config.read_text())["main"]).is_file():
    print("fixture worker entrypoint missing", file=sys.stderr, flush=True)
    sys.exit(1)

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"full" if full else b"baked"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

with http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["WRANGLER_PORT"])), Handler) as server:
    print("Ready on fixture", flush=True)
    server.serve_forever()
""")
        self.stub("wrangler", "exec " + shlex.quote(sys.executable) + " "
                  + shlex.quote(str(script)) + ' "$@"\n')
        write(self.config, '{"main":"fixture-worker.js"}\n')
        if full_worker:
            write(self.config.parent / "fixture-worker.js", "fixture")

    @contextlib.contextmanager
    def runtime_server(self):
        if shutil.which("node") is None:
            self.skipTest("Node is required")
        port, wrangler_port = free_port(), free_port()
        while wrangler_port == port:
            wrangler_port = free_port()
        env = dict(self.env, PORT=str(port), WRANGLER_PORT=str(wrangler_port))
        with (self.root / "runtime.log").open("w+") as log:
            server = subprocess.Popen(["node", str(DOCKER / "server.mjs")], env=env,
                                      stdout=log, stderr=subprocess.STDOUT)
            try:
                yield server, port
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()

    def read_runtime(self, port):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_import.json", timeout=1) as response:
            status = json.load(response)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1) as response:
                body = response.read().decode()
        except urllib.error.HTTPError as exc:
            body = str(exc.code)
        return status, body

    def wait_runtime(self, server, port, phase, build, degraded):
        deadline = time.monotonic() + 9
        status, body = {}, ""
        while time.monotonic() < deadline and server.poll() is None:
            try:
                status, body = self.read_runtime(port)
                if (status.get("phase") == phase and status.get("activeBuild") == build
                        and status.get("wranglerReady") is True and status.get("degraded") == degraded
                        and body == build):
                    return status
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        self.fail(f"runtime never reached {(phase, build, degraded)}: {status}, route={body}; "
                  f"calls={self.log.read_text()}")

    def assert_stays_baked(self, server, port, phase, full_attempts=2):
        status = self.wait_runtime(server, port, phase, "baked", True)
        self.assertIn("full build", status["runtimeProblem"].lower())
        time.sleep(2.2)  # longer than the existing restart interval
        status, body = self.read_runtime(port)
        self.assertEqual((status["activeBuild"], status["degraded"], body), ("baked", True, "baked"))
        self.assertEqual(self.log.read_text().count(str(self.config)), full_attempts)
        self.assert_unchanged_inputs()
        self.assertTrue(self.config.is_file())

    def test_current_broken_full_falls_back_despite_up_to_date_import(self):
        self.install_http_wrangler()
        with self.runtime_server() as (server, port):
            self.assert_stays_baked(server, port, "done")
        self.assertNotIn("npx", self.log.read_text())
        self.assertNotIn("gc", self.log.read_text())
        self.assertEqual((self.work / "built-from").read_text().strip(), BUILD_KEY)

    def test_broken_full_with_import_disabled_falls_back(self):
        self.install_http_wrangler()
        self.env["INFINITE_MAC_IMPORT"] = "none"
        with self.runtime_server() as (server, port):
            self.assert_stays_baked(server, port, "disabled")
        self.assertNotIn("npx", self.log.read_text())

    def test_valid_full_remains_ready_without_fallback(self):
        self.install_http_wrangler(full_worker=True)
        with self.runtime_server() as (server, port):
            self.wait_runtime(server, port, "done", "full", False)
            self.assertEqual(self.log.read_text().count(str(self.config)), 1)
        self.assert_unchanged_inputs()

    def test_full_can_recover_after_one_pre_ready_failure(self):
        self.install_http_wrangler(full_worker=True)
        self.env["STUB_FULL_FAIL_ONCE"] = str(self.root / "failed-once")
        with self.runtime_server() as (server, port):
            self.wait_runtime(server, port, "done", "full", False)
            calls = self.log.read_text()
            self.assertEqual(calls.count(str(self.config)), 2)
            self.assertNotIn(str(self.app / "baked/build/infinite_mac/wrangler.json"), calls)
        self.assert_unchanged_inputs()

    def test_broken_promoted_build_falls_back_and_is_not_repromoted_on_done(self):
        self.install_http_wrangler()
        self.config.unlink()
        self.stub("npx", """printf "npx %s\\n" "$*" >> "$STUB_LOG"
mkdir -p build/infinite_mac
printf '{"main":"fixture-worker.js"}\\n' > build/infinite_mac/wrangler.json
""")
        with self.runtime_server() as (server, port):
            self.assert_stays_baked(server, port, "done")
        self.assertEqual(self.log.read_text().count("npx vp build"), 1)

    def test_rejected_full_can_promote_new_build_after_build_ready(self):
        self.install_http_wrangler()
        gate = self.root / "repair-gate"
        self.env["REPAIR_GATE"] = str(gate)
        # Control timing without downloading anything or changing the stamps:
        # simulate the importer publishing a new complete replacement.
        write(self.src / "docker/import.sh", """#!/bin/sh
set -eu
while [ ! -f "$REPAIR_GATE" ]; do sleep 0.05; done
printf fixture > "$DATA_DIR/work/build/infinite_mac/fixture-worker.js"
echo "==> Build ready"
""")
        with self.runtime_server() as (server, port):
            self.wait_runtime(server, port, "running", "baked", True)
            write(gate, "go")
            self.wait_runtime(server, port, "done", "full", False)
            self.assertEqual(self.log.read_text().count(str(self.config)), 3)
        self.assert_unchanged_inputs()

    def test_server_disabled_does_not_rebuild(self):
        self.env["INFINITE_MAC_IMPORT"] = "none"
        self.start_server_and_get_status("disabled", "baked")
        self.assertFalse(self.config.exists())
        self.assertNotIn("npx", self.log.read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
