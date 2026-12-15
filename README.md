# Codex Voice Bridge for macOS

Use the microphone on this Mac with the native `/voice` command in an existing Codex CLI session on Linux. The bridge uses the configured SSH host and the same PulseAudio instance as Codex. Rex continues to carry the terminal session.

## Install

Requirements are macOS 12 or later, Xcode Command Line Tools with Swift and Python 3.9+, Apple OpenSSH, and FFmpeg with AVFoundation and FFplay. The app builds for the Mac's architecture. This installation targets an Intel Mac running macOS 15.4.1 with FFmpeg 8.1.1.

```sh
brew install ffmpeg
./install.sh --build
./install.sh --install
codex-voice setup --host devserver
codex-voice doctor --mic
```

The app installs in `~/Applications/Codex Voice.app` and the command in `/usr/local/bin/codex-voice`. The installer also accepts `CODEX_VOICE_APPS_DIR` and `CODEX_VOICE_BIN_DIR`. Open the app from Finder or use the CLI. The first explicit microphone request brings up the standard macOS permission dialog for Codex Voice. The menu shows **Microphone transmitting** and a red microphone while PCM is flowing. Quit from the menu before reinstalling.

## Use with Rex

1. Run `codex-voice start` or choose **Start microphone bridge** from the Codex Voice menu.
2. Open the existing Codex CLI session in Rex, enter `/voice`, and speak.
3. Run `codex-voice stop` or choose **Stop bridge** when finished.

```sh
codex-voice start --duplex       # Include Linux audio playback on the Mac
codex-voice restart             # Restart the current mode with current settings
codex-voice restart --mic-only  # Switch to microphone only
codex-voice toggle
codex-voice status
codex-voice devices
codex-voice devices --select 'Микрофон MacBook Pro'
codex-voice devices --select default
codex-voice doctor
codex-voice doctor --mic        # Short local PCM probe when the bridge is stopped
codex-voice logs -f
```

`status --json` and `devices --json` are also available. An active bridge restarts with the newly selected device. Names that uniquely identify an AVFoundation input are saved by name so they survive index changes after hotplug. An ambiguous name can be selected by index. Use macOS Sound settings to choose the input referenced by `default`. USB and Bluetooth devices must be connected and visible to AVFoundation.

## Configuration

`~/.config/codex-voice/config.json` contains the settings.

```json
{
  "sshHost": "devserver",
  "audioDevice": "default",
  "sampleRate": 48000,
  "channels": 1,
  "latencyMs": 30,
  "remoteInputSink": "codex_input",
  "remoteOutputSource": "codex_output.monitor",
  "duplex": false,
  "autoReconnect": true
}
```

Use an existing SSH alias that authenticates as the user running Codex. The bridge uses SSH config, known hosts and the SSH agent. The CLI passes the agent socket from its environment for the running bridge when available. For menu-only use, make the agent available to GUI apps or configure `IdentityAgent` in SSH config. With `duplex: true`, a plain `start` also opens return audio. Use `--mic-only` to override that preference.

## Audio paths and lifecycle

```text
Mac AVFoundation → FFmpeg → SSH → pacat → codex_input → codex_input.monitor → Codex /voice
Codex /voice → codex_output → codex_output.monitor → parec → SSH → FFplay → Mac speakers
```

The menu bar app owns one local Python supervisor. The CLI controls it through a private Unix socket. macOS grants microphone access to the app launched in the GUI session. There is no login item and no background microphone capture before an explicit start. The app and bridge stay available after the terminal closes.

Each direction has its own SSH connection. SSH keepalive, a PCM stall timeout, and exponential retry delays of 1 to 30 seconds handle lost connections. Each retry restarts its pipeline and discards the old buffers. macOS sleep and wake notifications close and rebuild the active channels. Stopping waits for the local capture, playback and SSH children to exit. Return audio failures are reported independently and the microphone can continue. Quitting the app also stops the bridge.

PCM is streamed through memory and SSH. Audio, transcripts, passwords and keys are absent from local application storage. In `status`, activity reflects recently forwarded PCM. Signal is a threshold on samples already passing through the bridge, so silence can coexist with active transmission. Logs contain process and connection diagnostics and rotate at 1 MiB with three archived files in `~/Library/Logs/Codex Voice`.

## PulseAudio devices on Linux

Run the provided checks as the same account as Codex, using that account's PulseAudio server.

```sh
ssh devserver 'sh -s -- --check' < server/pulse-setup.sh
ssh devserver 'sh -s -- --ensure' < server/pulse-setup.sh
```

`--check` reads live routing and devices. `--ensure` explicitly creates missing null sinks and their monitor sources. It serializes concurrent setup runs, checks live device names, and preserves current PulseAudio defaults. Use `pactl get-default-source` and `pactl get-default-sink` to verify that Codex defaults resolve to `codex_input.monitor` and `codex_output`.

A null sink loaded through `pactl load-module` lasts until the PulseAudio server exits. To provision the devices and defaults at every PulseAudio startup, review the commands printed by `server/pulse-setup.sh --print-persistence`. Add them once at the end of the server user's existing `${XDG_CONFIG_HOME:-$HOME/.config}/pulse/default.pa`. If the file is new, begin it with `.include /etc/pulse/default.pa` to retain the distribution configuration. Confirm that included files do not already define those sinks. The next planned PulseAudio startup will apply the configuration. Until then, `--ensure` can restore missing devices manually. The installer performs no remote configuration changes.

## Troubleshooting

- **Microphone permission.** Run `codex-voice doctor --mic` to prompt and check for PCM locally. Review **System Settings → Privacy & Security → Microphone → Codex Voice** if access was denied. A Bluetooth headset must expose an input device to macOS.
- **SSH or PulseAudio failure.** Run `codex-voice doctor`. Verify the SSH user, host key, agent, live sinks and sources. A running Codex session should use the same user and PulseAudio server as the bridge.
- **Text responses with silent return audio.** Begin with `start --duplex` and check the return state and Mac output mute. While Codex is responding, compare the sink ID of its stream in `pactl list sink-inputs` against `pactl list short sinks`. A stream on a different sink needs the selected Codex speaker or application routing corrected. A stream whose monitor remains silent points to the Codex output path or response modality. A snapshot taken while Codex is idle cannot distinguish these cases.
- **Voice conversation stops immediately.** On `devserver`, Codex CLI 0.177.4 opened both expected PulseAudio streams in a disposable Rex session and then reported `voice audio session stopped unexpectedly`. The Codex log identified the native helper's `Device` phase and exit code 37. The independent test tone below passed through the SSH return path. [Related native Codex voice issue](https://github.com/openai/codex/issues/47370)
- **Check the return transport independently.** Start duplex, then run the following on the Mac. Expect a two-second tone from the selected macOS output device. `status` may briefly show return signal after the tone. For a custom configuration, use the sink corresponding to `remoteOutputSource`.

```sh
ffmpeg -hide_banner -loglevel error -f lavfi \
  -i 'sine=frequency=640:sample_rate=48000:duration=2' -ac 1 -f s16le - |
  ssh -T devserver 'exec pacat --playback --raw --device=codex_output --format=s16le --rate=48000 --channels=1'
```

## Tests

```sh
/usr/bin/python3 -B -m unittest discover -s tests -v
```

The tests use temporary configuration and synthetic PCM processes to exercise locking, stop and cleanup, SSH failure, missing remote devices, permission denial, independent return failures, and the sleep/wake lifecycle.
