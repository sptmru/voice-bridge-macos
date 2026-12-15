"""Local CLI and audio bridge for the Codex Voice macOS app."""

import argparse
import asyncio
from array import array
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

CONFIG_DIR = Path.home() / ".config" / "codex-voice"
CONFIG = CONFIG_DIR / "config.json"
SOCKET = CONFIG_DIR / "bridge.sock"
LOG_DIR = Path.home() / "Library" / "Logs" / "Codex Voice"
LOG = LOG_DIR / "bridge.log"
RESOURCE = Path(__file__).resolve().parent
APP = RESOURCE.parent.parent
LOG_RATE = 1024 * 1024
READY = b"CODEX_VOICE_READY"
RETRY_MAX = 30
STABLE_SECONDS = 15
MEDIA_TIMEOUT = 4
DEPENDENCY_PATH = "/usr/local/bin:/opt/homebrew/bin:/opt/local/bin:/usr/bin:/bin"


class VoiceError(Exception):
    pass


class PermanentError(VoiceError):
    pass


class RemoteUnavailable(VoiceError):
    pass


@dataclass(frozen=True)
class Config:
    sshHost: str
    audioDevice: str = "default"
    sampleRate: int = 48000
    channels: int = 1
    latencyMs: int = 30
    remoteInputSink: str = "codex_input"
    remoteOutputSource: str = "codex_output.monitor"
    duplex: bool = False
    autoReconnect: bool = True

    def __post_init__(self):
        host = self.sshHost
        if not isinstance(host, str) or not re.fullmatch(
            r"(?:[A-Za-z0-9_][\w.-]*@)?(?:[A-Za-z0-9_][A-Za-z0-9_.:-]*|\[[0-9a-fA-F:]+\])", host
        ):
            raise VoiceError("sshHost must be an SSH host alias or [user@]hostname.")
        if (not isinstance(self.audioDevice, str) or not self.audioDevice.strip()
                or ":" in self.audioDevice or any(ord(c) < 32 for c in self.audioDevice)):
            raise VoiceError("audioDevice must be default, a device name, or an AVFoundation index.")
        for name in ("remoteInputSink", "remoteOutputSource"):
            value = getattr(self, name)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
                raise VoiceError(f"{name} must be a PulseAudio device name.")
        for name, low, high in (("sampleRate", 8000, 192000), ("channels", 1, 2), ("latencyMs", 10, 1000)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise VoiceError(f"{name} must be an integer between {low} and {high}.")
        for name in ("duplex", "autoReconnect"):
            if type(getattr(self, name)) is not bool:
                raise VoiceError(f"{name} must be a JSON boolean.")


def load_config():
    try:
        data = json.loads(CONFIG.read_text())
        return Config(**data)
    except FileNotFoundError:
        raise VoiceError("Run codex-voice setup --host SSH_ALIAS first.") from None
    except (TypeError, ValueError) as exc:
        raise VoiceError(f"Invalid config.json: {exc}") from None


def save_config(config):
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG_DIR, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(vars(config), output, indent=2, ensure_ascii=False)
            output.write("\n")
            output.close()
            temporary.replace(CONFIG)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def exclusive(path, nonblocking=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+") as lock:
        mode = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(lock, mode)
        yield


def tool(name):
    found = shutil.which(name, path=os.environ.get("PATH", "") + ":" + DEPENDENCY_PATH)
    if not found:
        raise PermanentError(f"{name} is missing. Install FFmpeg with Homebrew for ffmpeg and ffplay.")
    return found


def ssh(host, command):
    return [
        "/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1", "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2", "-o", "ControlMaster=no", "-o", "ControlPath=none",
        "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no", "-o", "RemoteCommand=none",
        "--", host, command,
    ]


def ssh_environment(agent):
    env = os.environ.copy()
    if agent:
        with suppress(OSError):
            if stat.S_ISSOCK(os.stat(agent).st_mode):
                env["SSH_AUTH_SOCK"] = agent
    return env


def audio_devices():
    result = subprocess.run(
        [tool("ffmpeg"), "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, errors="replace", timeout=8,
    )
    _, marker, audio = result.stderr.partition("AVFoundation audio devices:")
    if not marker:
        raise VoiceError(f"AVFoundation device enumeration failed: {result.stderr.strip()}")
    return [{"index": index, "name": name} for index, name in
            re.findall(r"\]\s*\[(\d+)\]\s+([^\r\n]+)", audio)]


def resolve_device(selection, devices):
    if selection == "default":
        return selection
    if selection.isdecimal():
        matches = [item for item in devices if item["index"] == selection]
    else:
        matches = [item for item in devices if item["name"] == selection]
    if len(matches) == 1:
        return matches[0]["index"]
    if matches:
        raise PermanentError(f"More than one device is named {selection!r}. Select an index from codex-voice devices.")
    raise VoiceError(f"Microphone {selection!r} is unavailable. Check codex-voice devices.")


def device_preference(selection, devices):
    if selection == "default":
        return selection
    index = resolve_device(selection, devices)
    name = next(item["name"] for item in devices if item["index"] == index)
    # Prefer a stable name when the AVFoundation index can change after hotplug.
    if ":" not in name and sum(item["name"] == name for item in devices) == 1:
        return name
    return index


def capture(config, device):
    return [
        tool("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-nostdin",
        "-f", "avfoundation", "-i", ":" + device, "-ac", str(config.channels),
        "-ar", str(config.sampleRate), "-f", "s16le", "pipe:1",
    ]


def playback(config):
    return [
        tool("ffplay"), "-hide_banner", "-loglevel", "warning", "-nostats", "-nodisp",
        "-autoexit", "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "1",
        "-f", "s16le", "-ar", str(config.sampleRate),
        "-ch_layout", "mono" if config.channels == 1 else "stereo", "-i", "pipe:0",
    ]


def remote_audio(config, microphone):
    listing = "sinks" if microphone else "sources"
    device = config.remoteInputSink if microphone else config.remoteOutputSource
    program = "pacat" if microphone else "parec"
    command = [program] + (["--playback"] if microphone else [])
    command += [
        "--raw", "--device=" + device, "--format=s16le", f"--rate={config.sampleRate}",
        f"--channels={config.channels}", f"--latency-msec={config.latencyMs}",
        "--client-name=codex-voice", "--stream-name=" + ("Mac microphone" if microphone else "Mac playback"),
    ]
    return (
        "command -v pactl >/dev/null && command -v " + program +
        " >/dev/null || { echo 'PulseAudio tools missing' >&2; exit 1; }; "
        "devices=$(pactl list short " + listing + ") || exit; "
        "printf '%s\\n' \"$devices\" | awk -v expected=" + shlex.quote(device) +
        " '$2 == expected { found=1 } END { exit !found }' || { echo " +
        shlex.quote(f"PulseAudio {listing}: {device} is missing") + " >&2; exit 1; }; "
        "printf '%s\\n' " + READY.decode() + " >&2; exec " + shlex.join(command)
    )


def retry_delay(failures):
    return min(RETRY_MAX, 2 ** min(failures, 5))


def pcm_peak(data):
    samples = array("h")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    low, high = min(samples), max(samples)
    return max(abs(low), abs(high))


async def timed(operation, seconds):
    # asyncio.wait_for in Python 3.9 can drop cancellation when I/O
    # completes in the same turn, leaving a capture alive after stop.
    task = asyncio.ensure_future(operation)
    try:
        if not (await asyncio.wait({task}, timeout=seconds))[0]:
            raise asyncio.TimeoutError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
async def child(command, **options):
    # Shield creation so cancellation never loses a child that is still spawning.
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(*command, limit=4096, **options))
    try:
        try:
            process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            process = await spawn
            raise
        yield process
    finally:
        if spawn.done() and not spawn.cancelled() and spawn.exception() is None:
            process = spawn.result()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
            # Discard unread PCM while waiting for EOF. A paused asyncio pipe otherwise
            # prevents Process.wait() from returning even after the OS reaps the child.
            if process.stdout:
                process.stdout._transport.close()
            if process.stdin and not process.stdin.is_closing():
                process.stdin.transport.abort()
            try:
                await timed(process.wait(), 1)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


@dataclass
class Channel:
    name: str
    state: str = "Connecting"
    retries: int = 0
    attempt: int = 0
    started: float = 0
    last_packet: float = 0
    last_signal: float = 0
    last_error: str = ""
    error_time: float = 0
    detail: str = ""
    task: object = field(default=None, repr=False)
    pids: set = field(default_factory=set, repr=False)

    @property
    def transferring(self):
        return self.state == "Streaming" and time.monotonic() - self.last_packet < 2

    def snapshot(self):
        return {
            "state": self.state, "transferring": self.transferring,
            "signal": time.monotonic() - self.last_signal < 2 if self.transferring else None,
            "reconnects": self.retries, "lastError": self.last_error or None,
        }


class Bridge:
    def __init__(self, authorization):
        self.authorization = authorization
        self.settings = None
        self.mic = None
        self.output = None
        self.enabled = False
        self.asleep = False
        self.started = 0
        self.agent = None
        self.microphone = None

    async def start(self, config, duplex, agent=None):
        if self.enabled:
            return False
        self.settings = config
        self.enabled = True
        self.started = time.monotonic()
        self.agent = agent
        self.microphone = None
        self.mic = Channel("microphone")
        self.output = Channel("return audio") if duplex else None
        logging.info("Bridge enabled for %s, microphone %s, duplex %s", config.sshHost, config.audioDevice, duplex)
        self.resume()
        return True

    def resume(self):
        for channel in (self.mic, self.output):
            if not channel:
                continue
            if self.asleep:
                channel.state = "Reconnecting"
            else:
                channel.task = asyncio.create_task(self.run_channel(channel))

    async def disconnect(self):
        tasks = [item.task for item in (self.mic, self.output) if item and item.task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for item in (self.mic, self.output):
            if item:
                item.task = None
                item.last_packet = item.last_signal = 0

    async def stop(self):
        self.enabled = False
        await self.disconnect()
        if self.mic:
            self.mic.state = "Stopped"
        if self.output:
            self.output.state = "Stopped"
        self.started = 0
        logging.info("Bridge stopped")

    async def set_sleep(self, asleep):
        if self.asleep == asleep:
            return
        self.asleep = asleep
        if not self.enabled:
            return
        if asleep:
            await self.disconnect()
        self.resume()

    def snapshot(self, configured=None):
        settings = self.settings if self.enabled else configured or self.settings
        mic = self.mic.snapshot() if self.mic else Channel("microphone", state="Stopped").snapshot()
        output = self.output.snapshot() if self.output else Channel("return audio", state="Disabled").snapshot()
        return {
            "state": mic["state"], "enabled": self.enabled, "sshHost": settings.sshHost if settings else None,
            "audioDevice": settings.audioDevice if settings else None,
            "resolvedMicrophone": self.microphone if self.enabled else None,
            "configuredDevice": configured.audioDevice if configured else None,
            "microphone": mic, "returnAudio": output, "duplex": self.output is not None and self.enabled,
            "uptimeSeconds": int(time.monotonic() - self.started) if self.started else 0,
            "reconnects": mic["reconnects"] + output["reconnects"],
            "lastError": self.latest_error(),
        }

    def latest_error(self):
        errors = [item for item in (self.mic, self.output) if item and item.last_error]
        return max(errors, key=lambda item: item.error_time).last_error if errors else None

    async def run_channel(self, channel):
        failures = 0
        microphone = channel is self.mic
        while self.enabled and not self.asleep:
            if channel.attempt:
                channel.retries += 1
            channel.attempt += 1
            channel.state = "Connecting" if channel.attempt == 1 else "Reconnecting"
            channel.started = channel.last_packet = channel.last_signal = 0
            channel.detail = ""
            try:
                permission = await self.authorization(True)
                if permission != "authorized":
                    raise PermanentError(
                        f"Microphone permission is {permission}. "
                        "Allow Codex Voice in System Settings → Privacy & Security → Microphone."
                    )
                await self.session(channel, microphone)
            except (OSError, VoiceError, asyncio.TimeoutError, subprocess.SubprocessError) as exc:
                detail = str(exc) or "Timed out waiting for audio or SSH."
                if channel.detail:
                    detail += f" ({channel.detail})"
                channel.last_error = detail
                channel.error_time = time.monotonic()
                channel.last_packet = channel.last_signal = 0
                logging.warning("%s: %s", channel.name, detail)
                if isinstance(exc, PermanentError) or not self.settings.autoReconnect:
                    channel.state = "Error"
                    return
                if channel.started and time.monotonic() - channel.started >= STABLE_SECONDS:
                    failures = 0
                channel.state = "Reconnecting"
                await asyncio.sleep(retry_delay(failures))
                failures += 1
            except Exception as exc:
                channel.last_error = f"{type(exc).__name__}: {exc}"
                channel.error_time = time.monotonic()
                channel.state = "Error"
                logging.exception("%s stopped unexpectedly", channel.name)
                return

    async def session(self, channel, microphone):
        config = self.settings
        if microphone:
            devices = await asyncio.to_thread(audio_devices) if config.audioDevice != "default" else []
            index = resolve_device(config.audioDevice, devices)
            if devices:
                self.microphone = next(item["name"] for item in devices if item["index"] == index)
            local_command = capture(config, index)
        else:
            local_command = playback(config)
        logging.info("Opening %s over SSH", channel.name)
        devnull, pipe = asyncio.subprocess.DEVNULL, asyncio.subprocess.PIPE
        async with child(
            ssh(config.sshHost, remote_audio(config, microphone)),
            stdin=pipe if microphone else devnull, stdout=devnull if microphone else pipe,
            stderr=pipe, env=ssh_environment(self.agent),
        ) as remote:
            ready = asyncio.get_running_loop().create_future()
            remote_log = asyncio.create_task(self.diagnostics(remote, channel, "SSH/PulseAudio", ready))
            channel.pids.add(remote.pid)
            try:
                await timed(ready, 12)
                async with child(
                    local_command, stdin=devnull if microphone else pipe,
                    stdout=pipe if microphone else devnull, stderr=pipe
                ) as local:
                    channel.pids.add(local.pid)
                    local_log = asyncio.create_task(self.diagnostics(local, channel, "FFmpeg" if microphone else "FFplay"))
                    try:
                        source, destination = (local, remote) if microphone else (remote, local)
                        await self.relay(channel, source, destination, config)
                    finally:
                        local_log.cancel()
                        await asyncio.gather(local_log, return_exceptions=True)
                        channel.pids.discard(local.pid)
            finally:
                remote_log.cancel()
                await asyncio.gather(remote_log, return_exceptions=True)
                channel.pids.discard(remote.pid)

    @staticmethod
    async def diagnostics(process, channel, label, ready=None):
        try:
            async for line in process.stderr:
                if ready and line.strip() == READY:
                    if not ready.done():
                        ready.set_result(True)
                    continue
                message = line.decode(errors="replace").strip()
                if message:
                    channel.detail = message[:500]
                    logging.warning("%s %s: %s", channel.name, label, message[:1000])
        finally:
            if ready and not ready.done():
                ready.set_exception(RemoteUnavailable(channel.detail or "SSH closed before PulseAudio was ready."))

    @staticmethod
    async def relay(channel, source, destination, config):
        frame = config.channels * 2
        size = min(4096, max(frame, config.sampleRate // 50 * frame))
        output = destination.stdin
        output.transport.set_write_buffer_limits(high=size, low=0)
        while True:
            if destination.returncode is not None:
                raise VoiceError(f"Playback process exited ({destination.returncode}).")
            try:
                data = await timed(source.stdout.readexactly(size), MEDIA_TIMEOUT)
                output.write(data)
                await timed(output.drain(), MEDIA_TIMEOUT)
            except asyncio.IncompleteReadError:
                raise VoiceError(f"Audio input closed (process exit {source.returncode}).") from None
            except asyncio.TimeoutError:
                raise VoiceError("Audio stalled; the connection and its buffers were discarded.") from None
            now = time.monotonic()
            if not channel.started:
                channel.started = now
                channel.state = "Streaming"
                logging.info("%s streaming", channel.name)
            channel.last_packet = now
            if pcm_peak(data) >= 64:
                channel.last_signal = now


async def read_command(command, *, timeout=10, env=None):
    async with child(
        command, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
    ) as process:
        out, err = await timed(process.communicate(), timeout)
        return process.returncode, out.decode(errors="replace"), err.decode(errors="replace")


REMOTE_DOCTOR = """
export LC_ALL=C
printf 'SSH: %s on %s (uid %s)\\n' "$(id -un)" "$(hostname)" "$(id -u)"
printf '\\nCodex process owners:\\n'
{ ps -C codex -o user= 2>/dev/null; ps -C codex-tui -o user= 2>/dev/null; } | sort -u
for tool in pactl pacat parec; do
    command -v "$tool" || { echo "Missing $tool" >&2; exit 1; }
done
printf '\\nPulseAudio:\\n'
pactl info | awk '/^(Server Name|Server Version|Default Sink|Default Source):/'
sinks=$(pactl list short sinks) && sources=$(pactl list short sources) || exit 1
printf '\\nSinks:\\n%s\\nSources:\\n%s\\n' "$sinks" "$sources"
printf '\\nPlayback/capture streams:\\n'
for type in sink-inputs source-outputs; do
    pactl list "$type" | awk '/^(Sink Input|Source Output) #/ || /^[[:space:]]*(Sink:|Source:|application.name =|application.process.binary =)/'
done
default_sink=$(pactl get-default-sink) || exit 1
default_source=$(pactl get-default-source) || exit 1
has_device() {
    awk -v expected="$1" '$2 == expected { found=1 } END { exit !found }'
}
if printf '%s\\n' "$sinks" | has_device "$expected_input"; then
    printf '\\nMicrophone injection sink: %s\\n' "$expected_input"
else
    printf '\\nMissing microphone injection sink: %s\\n' "$expected_input" >&2
    failed=1
fi
if printf '%s\\n' "$sources" | has_device "$expected_output"; then
    printf 'Return audio source: %s\\n' "$expected_output"
else
    printf 'Missing return audio source: %s\\n' "$expected_output" >&2
    failed=1
fi
if [ "$default_source" != "$expected_input.monitor" ]; then
    printf 'Routing: set the Codex microphone to %s.monitor if it uses another source.\\n' "$expected_input"
fi
case "$expected_output" in
    *.monitor)
        if [ "$default_sink" != "${expected_output%.monitor}" ]; then
            printf 'Routing: set the Codex speaker to %s if it uses another sink.\\n' "${expected_output%.monitor}"
        fi ;;
esac
case "$(id -un)" in
    "$(ps -C codex -o user= 2>/dev/null | awk -v user="$(id -un)" '$1==user { print $1; exit }')") ;;
    *) printf 'Check that SSH and the Codex session run as the same user.\\n' ;;
esac
exit "${failed:-0}"
"""


async def mic_probe(config):
    devices = await asyncio.to_thread(audio_devices) if config.audioDevice != "default" else []
    index = resolve_device(config.audioDevice, devices)
    async with child(capture(config, index), stdin=asyncio.subprocess.DEVNULL,
                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE) as process:
        try:
            data = await timed(process.stdout.readexactly(config.channels * 2 * 256), 4)
        except asyncio.IncompleteReadError:
            error = await process.stderr.read(2000)
            raise VoiceError(error.decode(errors="replace").strip() or "Microphone produced no PCM.") from None
        except asyncio.TimeoutError:
            raise VoiceError("Timed out waiting for microphone PCM.") from None
        return pcm_peak(data)


class Service:
    def __init__(self):
        self.bridge = Bridge(self.authorization)
        self.mutations = asyncio.Lock()
        self.permission_lock = asyncio.Lock()
        self.pending = {}
        self.sequence = 0
        self.closing = asyncio.Event()
        self.mic_test = None
        self.power_events = set()

    async def authorization(self, request):
        async with self.permission_lock:
            self.sequence += 1
            serial = str(self.sequence)
            future = self.pending[serial] = asyncio.get_running_loop().create_future()
            try:
                print(f"auth {serial} {'request' if request else 'check'}", flush=True)
                return await timed(future, 90 if request else 3)
            except asyncio.TimeoutError:
                if request:
                    raise PermanentError("Microphone authorization timed out. Respond to the macOS prompt and restart.") from None
                return "unknown"
            finally:
                self.pending.pop(serial, None)

    async def app_events(self):
        reader = asyncio.StreamReader()
        await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        try:
            async for line in reader:
                event = line.decode().strip()
                if event.startswith("auth "):
                    _, serial, state = event.split(" ", 2)
                    future = self.pending.get(serial)
                    if future and not future.done():
                        future.set_result(state)
                elif event in ("sleep", "wake"):
                    task = asyncio.create_task(self.set_sleep(event == "sleep"))
                    self.power_events.add(task)
                    task.add_done_callback(self.power_events.discard)
                elif event == "quit":
                    break
        finally:
            self.closing.set()

    async def set_sleep(self, asleep):
        async with self.mutations:
            if asleep:
                await self.stop_mic_test()
            await self.bridge.set_sleep(asleep)

    async def stop_mic_test(self):
        if self.mic_test and not self.mic_test.done():
            self.mic_test.cancel()
            await asyncio.gather(self.mic_test, return_exceptions=True)

    async def dispatch(self, request):
        command = request["command"]
        if command == "status":
            with suppress(VoiceError):
                return self.bridge.snapshot(load_config())
            return self.bridge.snapshot()
        if command == "doctor":
            return await self.doctor(request)
        async with self.mutations:
            if self.closing.is_set():
                raise VoiceError("Codex Voice is quitting.")
            if command == "stop" or command == "toggle" and self.bridge.enabled:
                await self.stop_mic_test()
                await self.bridge.stop()
                return {"changed": True, **self.bridge.snapshot()}
            if command == "select":
                with exclusive(CONFIG_DIR / "config.lock"):
                    config = load_config()
                    selection = request["device"]
                    devices = await asyncio.to_thread(audio_devices) if selection != "default" else []
                    device = device_preference(selection, devices)
                    config = Config(**{**vars(config), "audioDevice": device})
                    save_config(config)
                if not self.bridge.enabled:
                    return {"changed": True, **self.bridge.snapshot(config)}
            elif command in ("start", "toggle", "restart"):
                config = load_config()
            else:
                raise VoiceError(f"Unknown request: {command}")
            mode = request.get("duplex")
            if mode is None:
                mode = bool(self.bridge.output) if self.bridge.enabled and command in ("select", "restart") else config.duplex
            agent = request.get("agent") or self.bridge.agent
            if command in ("restart", "select") and self.bridge.enabled:
                await self.bridge.stop()
            await self.stop_mic_test()
            if self.closing.is_set():
                raise VoiceError("Codex Voice is quitting.")
            changed = await self.bridge.start(config, mode, agent)
            return {"changed": changed, **self.bridge.snapshot(config)}

    async def doctor(self, request):
        lines = [f"macOS {platform.mac_ver()[0]}, {platform.machine()}, Python {platform.python_version()}"]
        ok = True
        for name, flag in (("ffmpeg", "-version"), ("ffplay", "-version"), ("ssh", "-V")):
            try:
                code, out, err = await read_command([tool(name), flag])
                lines.append((out or err).splitlines()[0])
                ok = ok and code == 0
            except (OSError, VoiceError, asyncio.TimeoutError, IndexError) as exc:
                lines.append(f"{name}: unavailable ({exc})")
                ok = False
        config = None
        try:
            config = load_config()
            devices = await asyncio.to_thread(audio_devices)
            resolve_device(config.audioDevice, devices)
            lines.append(f"Microphone: {config.audioDevice}. Available: " +
                         (", ".join(item["name"] for item in devices) or "none"))
            ok = ok and bool(devices)
        except (VoiceError, subprocess.SubprocessError) as exc:
            lines.append(str(exc))
            ok = False
            if config is None:
                return {"ok": False, "lines": lines}
        if request.get("mic"):
            async with self.mutations:
                sample = None
                if self.bridge.enabled:
                    active = self.bridge.snapshot()["microphone"]
                    lines.append("Active bridge: microphone PCM " + ("is flowing." if active["transferring"] else "is unavailable."))
                    ok = ok and active["transferring"]
                elif self.bridge.asleep:
                    lines.append("The Mac is sleeping. Run the probe after it wakes.")
                    ok = False
                else:
                    if not self.mic_test or self.mic_test.done():
                        self.mic_test = asyncio.create_task(self.test_microphone(config))
                    sample = self.mic_test
            if sample:
                try:
                    level = await sample
                    lines.append(f"Microphone opened and produced PCM (peak {level}/32768).")
                except (VoiceError, OSError, asyncio.TimeoutError) as exc:
                    lines.append(f"Microphone probe failed: {exc}")
                    ok = False
                except asyncio.CancelledError:
                    if not sample.cancelled():
                        raise
                    lines.append("Microphone probe cancelled.")
                    ok = False
        permission = await self.authorization(False)
        lines.append(f"macOS microphone permission: {permission}")
        if not request.get("mic"):
            ok = ok and permission == "authorized"
            if permission != "authorized":
                lines.append("Run codex-voice doctor --mic to request access and test a short local sample.")
        remote = (f"expected_input={shlex.quote(config.remoteInputSink)}; "
                  f"expected_output={shlex.quote(config.remoteOutputSource)}; " + REMOTE_DOCTOR)
        try:
            code, out, err = await read_command(ssh(config.sshHost, remote), timeout=15, env=ssh_environment(request.get("agent")))
            lines += [part.strip() for part in (out, err) if part.strip()]
            ok = ok and code == 0
        except (OSError, VoiceError, asyncio.TimeoutError) as exc:
            lines.append(f"SSH {config.sshHost}: {str(exc) or 'diagnostics timed out'}")
            ok = False
        return {"ok": ok, "lines": lines}

    async def test_microphone(self, config):
        if await self.authorization(True) != "authorized":
            raise VoiceError("Allow Codex Voice access in System Settings → Privacy & Security → Microphone.")
        return await mic_probe(config)

    async def connection(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 3)
            reply = await self.dispatch(json.loads(line))
        except Exception as exc:
            reply = {"error": str(exc) or type(exc).__name__}
        try:
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()

    async def serve(self):
        SOCKET.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self.connection, str(SOCKET), limit=16384)
        SOCKET.chmod(0o600)
        loop = asyncio.get_running_loop()
        for item in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(item, self.closing.set)
        events = asyncio.create_task(self.app_events())
        try:
            await self.closing.wait()
        finally:
            server.close()
            await server.wait_closed()
            events.cancel()
            await asyncio.gather(events, return_exceptions=True)
            await asyncio.gather(*self.power_events, return_exceptions=True)
            async with self.mutations:
                await self.stop_mic_test()
                await self.bridge.stop()
            SOCKET.unlink(missing_ok=True)


async def serve():
    await Service().serve()


def run_service():
    os.umask(0o077)
    with exclusive(CONFIG_DIR / "bridge.lock", nonblocking=True):
        LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler = RotatingFileHandler(LOG, maxBytes=LOG_RATE, backupCount=3, encoding="utf-8")
        logging.basicConfig(handlers=[handler], level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        try:
            asyncio.run(serve())
        except Exception:
            logging.exception("Audio service failed")
            raise


def rpc(command, *, launch=False, timeout=8, **options):
    request = json.dumps({"command": command, "agent": os.environ.get("SSH_AUTH_SOCK"), **options}) + "\n"
    deadline = time.monotonic() + 8
    opened = False
    while True:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            try:
                client.connect(str(SOCKET))
            except (FileNotFoundError, ConnectionRefusedError):
                if not launch:
                    return None
                if not opened:
                    app = APP if APP.suffix == ".app" else Path.home() / "Applications" / "Codex Voice.app"
                    result = subprocess.run(["/usr/bin/open", "-g", "-a", str(app)], capture_output=True, text=True, timeout=10)
                    if result.returncode:
                        raise VoiceError(result.stderr.strip() or "Could not open Codex Voice.app.")
                    opened = True
                if time.monotonic() >= deadline:
                    raise VoiceError(f"Codex Voice did not start. See {LOG}.")
                time.sleep(0.15)
                continue
            client.sendall(request.encode())
            with client.makefile("r") as response:
                line = response.readline()
                if not line:
                    raise VoiceError("Codex Voice closed the connection.")
                reply = json.loads(line)
            if "error" in reply:
                raise VoiceError(reply["error"])
            return reply


def select_stopped(device):
    with exclusive(CONFIG_DIR / "config.lock"):
        config = load_config()
        devices = audio_devices() if device != "default" else []
        device = device_preference(device, devices)
        config = Config(**{**vars(config), "audioDevice": device})
        save_config(config)
        return Bridge(None).snapshot(config)


def format_status(status):
    mic, output = status["microphone"], status["returnAudio"]
    display_mic = status["resolvedMicrophone"] or status["audioDevice"] or "—"
    signal_text = {True: "detected", False: "below threshold", None: "unavailable"}[mic["signal"]]
    return "\n".join([
        f"Bridge        {status['state']}",
        f"SSH host      {status['sshHost'] or '—'}",
        f"Microphone    {display_mic}",
        f"Transmission  {'active' if mic['transferring'] else 'inactive'}",
        f"Mic signal    {signal_text}",
        f"Return audio  {output['state']}" + (" (signal detected)" if output["signal"] else ""),
        f"Uptime        {status['uptimeSeconds']}s",
        f"Reconnects    {status['reconnects']}",
        f"Last error    {status['lastError'] or '—'}",
    ])


def parser():
    cli = argparse.ArgumentParser(prog="codex-voice", description="Bridge this Mac's microphone to native Codex voice over SSH.")
    commands = cli.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="create or update local settings")
    setup.add_argument("--host", metavar="SSH_ALIAS")
    setup.add_argument("--device", metavar="NAME_OR_INDEX")
    for name in ("start", "restart", "toggle"):
        sub = commands.add_parser(name, help=f"{name} the audio bridge")
        mode = sub.add_mutually_exclusive_group()
        mode.add_argument("--duplex", dest="duplex", action="store_true", default=None)
        mode.add_argument("--mic-only", dest="duplex", action="store_false", default=None)
    commands.add_parser("stop", help="stop capture, playback and SSH")
    status = commands.add_parser("status", help="show activity, uptime and errors")
    status.add_argument("--json", action="store_true")
    doctor = commands.add_parser("doctor", help="check local audio, SSH and PulseAudio routing")
    doctor.add_argument("--mic", action="store_true", help="also request access and test microphone PCM locally")
    devices = commands.add_parser("devices", help="list or select an AVFoundation microphone")
    devices.add_argument("--json", action="store_true")
    devices.add_argument("--select", metavar="NAME_OR_INDEX")
    logs = commands.add_parser("logs", help="show the service log")
    action = logs.add_mutually_exclusive_group()
    action.add_argument("--follow", "-f", action="store_true")
    action.add_argument("--path", action="store_true")
    return cli


def main():
    if sys.argv[1:] == ["_service"]:
        run_service()
        return 0
    args = parser().parse_args()
    command = args.command
    if command == "setup":
        with exclusive(CONFIG_DIR / "config.lock"):
            data = vars(load_config()) if CONFIG.exists() else {}
            if args.host:
                data["sshHost"] = args.host
            if args.device:
                data["audioDevice"] = args.device
            if not data.get("sshHost"):
                if not sys.stdin.isatty():
                    raise VoiceError("Supply an SSH alias with codex-voice setup --host SSH_ALIAS.")
                data["sshHost"] = input("SSH host or alias: ").strip()
            config = Config(**data)
            save_config(config)
        print(f"Settings saved to {CONFIG}")
    elif command == "status":
        status = rpc("status")
        if status is None:
            config = None
            with suppress(VoiceError):
                config = load_config()
            status = Bridge(None).snapshot(config)
        print(json.dumps(status) if args.json else format_status(status))
    elif command == "devices":
        if args.select:
            status = rpc("select", device=args.select, timeout=20) or select_stopped(args.select)
            print(json.dumps(status) if args.json else format_status(status))
        else:
            devices = audio_devices()
            if args.json:
                print(json.dumps(devices))
            else:
                print("default\tSystem default")
                for item in devices:
                    print(f"{item['index']}\t{item['name']}")
    elif command == "doctor":
        reply = rpc("doctor", launch=True, timeout=125, mic=args.mic)
        print("\n".join(reply["lines"]))
        return 0 if reply["ok"] else 1
    elif command == "logs":
        if args.path:
            print(LOG)
        elif not LOG.is_file():
            print(f"No log yet. Future logs: {LOG}")
        else:
            options = ["-n", "100", "-F"] if args.follow else ["-n", "100"]
            return subprocess.call(["/usr/bin/tail", *options, str(LOG)])
    elif command == "stop":
        rpc("stop")
        print("Stopped. Microphone transmission is off.")
    else:
        load_config()
        reply = rpc(command, launch=True, duplex=args.duplex)
        if not reply["changed"]:
            print("Bridge is already enabled. Use restart to change its mode.")
        print(format_status(reply))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (VoiceError, OSError, subprocess.SubprocessError) as error:
        print(f"codex-voice: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
