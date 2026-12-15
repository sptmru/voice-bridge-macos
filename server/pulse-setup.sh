#!/bin/sh
set -eu

input=codex_input
output=codex_output
mode=${1:---check}
case "$mode" in
    --print-persistence)
        cat <<'PA'
load-module module-null-sink sink_name=codex_input rate=48000 channels=2
load-module module-null-sink sink_name=codex_output rate=48000 channels=2
set-default-source codex_input.monitor
set-default-sink codex_output
PA
        exit
        ;;
    --check|--ensure) ;;
    *) printf 'Usage: %s [--check | --ensure | --print-persistence]\n' "$0" >&2; exit 2 ;;
esac

for dependency in pactl pacat parec; do
    command -v "$dependency" >/dev/null || { printf 'Missing %s\n' "$dependency" >&2; exit 1; }
done
# Query shared state inside the lock when asked to create devices. Existing streams
# and session defaults are left to PulseAudio and the operator.
if [ "$mode" = --ensure ]; then
    command -v flock >/dev/null || { printf 'Missing flock\n' >&2; exit 1; }
    umask 077
    state_dir=${XDG_RUNTIME_DIR:-"${XDG_STATE_HOME:-"$HOME/.local/state"}"}
    mkdir -p "$state_dir"
    exec 9>"$state_dir/codex-voice-pulse.lock"
    flock -x 9
fi

info=$(LC_ALL=C pactl info)
printf '%s\n' "$info" | awk '/^(Server Name|Server Version|Default Sink|Default Source):/'
has_device() {
    devices=$(pactl list short "$1") || return 2
    printf '%s\n' "$devices" | awk -v expected="$2" '$2 == expected { found=1 } END { exit !found }'
}
ensure_sink() {
    if has_device sinks "$1"; then
        return
    else
        result=$?
    fi
    if [ "$result" -eq 1 ] && [ "$mode" = --ensure ]; then
        pactl load-module module-null-sink "sink_name=$1" rate=48000 channels=2 >/dev/null
    fi
}
ensure_sink "$input"
ensure_sink "$output"

failed=0
for sink in "$input" "$output"; do
    if has_device sinks "$sink"; then printf 'Sink ready: %s\n' "$sink"
    else printf 'Sink unavailable: %s\n' "$sink" >&2; failed=1; fi
    if has_device sources "$sink.monitor"; then printf 'Monitor ready: %s.monitor\n' "$sink"
    else printf 'Monitor unavailable: %s.monitor\n' "$sink" >&2; failed=1; fi
done
exit "$failed"
