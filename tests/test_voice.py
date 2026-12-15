import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import voice


WRITER = """
import os, time
while True:
    os.write(1, b'\\x00\\x03' * 960)
    time.sleep(0.02)
"""
SINK = """
import os, pathlib, sys
flag = pathlib.Path(sys.argv[1])
if flag.exists():
    print(flag.read_text(), file=sys.stderr, flush=True)
    sys.exit(1)
print('CODEX_VOICE_READY', file=sys.stderr, flush=True)
while os.read(0, 1920):
    if flag.exists():
        sys.exit(255)
"""
REMOTE_SOURCE = "import sys; print('CODEX_VOICE_READY', file=sys.stderr, flush=True)\n" + WRITER


class SettingsTests(unittest.TestCase):
    def test_round_trip_and_private_atomic_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(voice, "CONFIG_DIR", root), patch.object(voice, "CONFIG", root / "config.json"):
                config = voice.Config("user@devserver", audioDevice="Микрофон MacBook Pro")
                voice.save_config(config)
                self.assertEqual(voice.load_config(), config)
                self.assertEqual((root / "config.json").stat().st_mode & 0o777, 0o600)
                self.assertEqual(list(root.iterdir()), [root / "config.json"])

    def test_partial_config_and_bad_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            with patch.object(voice, "CONFIG", path):
                path.write_text(json.dumps({"sshHost": "devserver"}))
                self.assertEqual(voice.load_config(), voice.Config("devserver"))
                path.write_text("{ broken")
                with self.assertRaisesRegex(voice.VoiceError, "Invalid config"):
                    voice.load_config()
        for fields in (
            {"sshHost": "-oProxyCommand=bad"}, {"channels": True}, {"latencyMs": 0},
            {"remoteInputSink": "sink; exit 1"}, {"audioDevice": ":0"},
        ):
            with self.subTest(fields=fields), self.assertRaises(voice.VoiceError):
                voice.Config(**{"sshHost": "devserver", **fields})

    def test_backoff_caps_and_preserves_first_delay(self):
        self.assertEqual([voice.retry_delay(i) for i in range(9)], [1, 2, 4, 8, 16, 30, 30, 30, 30])

    def test_device_switch_prefers_stable_names_and_handles_duplicates(self):
        devices = [{"index": "0", "name": "MacBook"}, {"index": "2", "name": "USB"}, {"index": "4", "name": "USB"}]
        self.assertEqual(voice.device_preference("0", devices), "MacBook")
        self.assertEqual(voice.device_preference("2", devices), "2")
        self.assertEqual(voice.resolve_device("default", devices), "default")
        with self.assertRaisesRegex(voice.VoiceError, "More than one"):
            voice.resolve_device("USB", devices)
        with self.assertRaisesRegex(voice.VoiceError, "unavailable"):
            voice.resolve_device("Bluetooth", devices)

    def test_process_lock_blocks_other_invocations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bridge.lock"
            with voice.exclusive(path, nonblocking=True):
                runner = "import sys; from pathlib import Path; from voice import exclusive\nwith exclusive(Path(sys.argv[1]), nonblocking=True): pass"
                result = subprocess.run([sys.executable, "-B", "-c", runner, str(path)], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"BlockingIOError", result.stderr)
            with voice.exclusive(path, nonblocking=True):
                pass

    def test_start_default_and_explicit_modes(self):
        cli = voice.parser()
        self.assertIsNone(cli.parse_args(["start"]).duplex)
        self.assertIs(cli.parse_args(["start", "--duplex"]).duplex, True)
        self.assertIs(cli.parse_args(["start", "--mic-only"]).duplex, False)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = voice.Config("devserver")
        self.temp = tempfile.TemporaryDirectory()
        self.flag = Path(self.temp.name) / "failure"
        self.addCleanup(self.temp.cleanup)
        self.auth = AsyncMock(return_value="authorized")
        self.bridge = voice.Bridge(self.auth)
        self.addAsyncCleanup(self.bridge.stop)
        for name, replacement in {
            "capture": lambda *_: self.child(WRITER),
            "playback": lambda *_: self.child("import sys\nwhile sys.stdin.buffer.read(1920): pass"),
            "ssh": self.fake_ssh,
            "retry_delay": lambda _: 0.12,
        }.items():
            patcher = patch.object(voice, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def child(code, *arguments):
        return [sys.executable, "-B", "-c", code, *map(str, arguments)]

    def fake_ssh(self, _, command):
        if "--playback" in command:
            return self.child(SINK, self.flag)
        return self.child(REMOTE_SOURCE)

    async def wait_for(self, predicate):
        async def poll():
            while not predicate():
                await asyncio.sleep(0.025)
        await asyncio.wait_for(poll(), 5)

    def assert_reaped(self, pids):
        self.assertTrue(pids)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    async def test_duplex_only_one_instance_and_no_children_after_stop(self):
        self.assertTrue(await self.bridge.start(self.config, True))
        await self.wait_for(lambda: self.bridge.mic.transferring and self.bridge.output.transferring)
        pids = self.bridge.mic.pids | self.bridge.output.pids
        self.assertEqual(len(pids), 4)
        self.assertTrue(self.bridge.snapshot()["microphone"]["signal"])
        self.assertFalse(await self.bridge.start(self.config, False))
        self.assertEqual(pids, self.bridge.mic.pids | self.bridge.output.pids)
        await self.bridge.stop()
        self.assert_reaped(pids)
        self.assertEqual(self.bridge.snapshot()["state"], "Stopped")

    async def test_ssh_disconnect_restarts_pipeline_with_fresh_processes(self):
        await self.bridge.start(self.config, False)
        await self.wait_for(lambda: self.bridge.mic.transferring)
        pids = set(self.bridge.mic.pids)
        self.flag.write_text("network unreachable")
        await self.wait_for(lambda: self.bridge.mic.state == "Reconnecting")
        self.assert_reaped(pids)
        self.flag.unlink()
        await self.wait_for(lambda: self.bridge.mic.transferring)
        self.assertGreater(self.bridge.snapshot()["reconnects"], 0)
        self.assertTrue(pids.isdisjoint(self.bridge.mic.pids))

    async def test_missing_remote_sink_and_recovery(self):
        self.flag.write_text("PulseAudio sinks: codex_input is missing")
        await self.bridge.start(self.config, False)
        await self.wait_for(lambda: self.bridge.mic.state == "Reconnecting")
        self.assertIn("codex_input is missing", self.bridge.snapshot()["lastError"])
        self.assertFalse(self.bridge.mic.pids)
        self.flag.unlink()
        await self.wait_for(lambda: self.bridge.mic.transferring)

    async def test_host_unavailable_with_reconnect_disabled(self):
        self.flag.write_text("ssh: connection refused")
        await self.bridge.start(replace(self.config, autoReconnect=False), False)
        await self.wait_for(lambda: self.bridge.mic.state == "Error")
        self.assertIn("connection refused", self.bridge.snapshot()["lastError"])
        self.assertEqual(self.bridge.snapshot()["reconnects"], 0)

    async def test_microphone_denied(self):
        self.auth.return_value = "denied"
        await self.bridge.start(self.config, False)
        await self.wait_for(lambda: self.bridge.mic.state == "Error")
        self.assertIn("permission is denied", self.bridge.snapshot()["lastError"])
        self.assertFalse(self.bridge.mic.pids)

    async def test_sleep_wake_and_stop_during_sleep(self):
        await self.bridge.start(self.config, False)
        await self.wait_for(lambda: self.bridge.mic.transferring)
        pids = set(self.bridge.mic.pids)
        await self.bridge.set_sleep(True)
        self.assert_reaped(pids)
        self.assertFalse(self.bridge.mic.transferring)
        await self.bridge.set_sleep(False)
        await self.wait_for(lambda: self.bridge.mic.transferring)
        self.assertTrue(pids.isdisjoint(self.bridge.mic.pids))
        await self.bridge.set_sleep(True)
        await self.bridge.stop()
        await self.bridge.set_sleep(False)
        self.assertEqual(self.bridge.snapshot()["state"], "Stopped")

    async def test_return_failure_does_not_stop_microphone(self):
        original = self.fake_ssh
        def broken_output(host, command):
            if "--playback" in command:
                return original(host, command)
            return self.child("import sys; print('monitor unavailable', file=sys.stderr); sys.exit(1)")
        with patch.object(voice, "ssh", broken_output):
            await self.bridge.start(replace(self.config, autoReconnect=False), True)
            await self.wait_for(lambda: self.bridge.mic.transferring and self.bridge.output.state == "Error")
            self.assertEqual(self.bridge.snapshot()["state"], "Streaming")


if __name__ == "__main__":
    unittest.main()
