#!/bin/sh
set -eu

project=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
build_dir=${CODEX_VOICE_BUILD_DIR:-"$project/build"}
bundle="$build_dir/Codex Voice.app"
apps_dir=${CODEX_VOICE_APPS_DIR:-"$HOME/Applications"}
bin_dir=${CODEX_VOICE_BIN_DIR:-/usr/local/bin}

case "${1:-}" in
    --build)
        mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources" "$build_dir/module-cache"
        /usr/bin/swiftc -swift-version 5 -O -module-cache-path "$build_dir/module-cache" \
            -target "$(uname -m)-apple-macos12.0" "$project/macos/CodexVoice.swift" \
            -o "$bundle/Contents/MacOS/CodexVoice"
        cp "$project/macos/Info.plist" "$bundle/Contents/Info.plist"
        install -m 644 "$project/voice.py" "$bundle/Contents/Resources/voice.py"
        install -m 755 "$project/macos/codex-voice" "$bundle/Contents/Resources/codex-voice"
        /usr/bin/codesign --force --sign - "$bundle"
        ;;
    --install)
        /usr/bin/codesign --verify --strict "$bundle"
        app="$apps_dir/Codex Voice.app"
        launcher="$app/Contents/Resources/codex-voice"
        cli="$bin_dir/codex-voice"
        if [ -e "$cli" ] || [ -L "$cli" ]; then
            if [ ! -L "$cli" ] || [ "$(readlink "$cli")" != "$launcher" ]; then
                printf 'Existing executable at %s. Select another directory with CODEX_VOICE_BIN_DIR.\n' "$cli" >&2
                exit 1
            fi
        fi
        if [ -d "$app" ]; then
            if [ "$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$app/Contents/Info.plist")" != online.sptm.codex-voice ]; then
                printf 'Existing app at %s. Select another directory with CODEX_VOICE_APPS_DIR.\n' "$app" >&2
                exit 1
            fi
            if /usr/bin/pgrep -x CodexVoice >/dev/null; then
                printf 'Quit Codex Voice from its menu before updating.\n' >&2
                exit 1
            fi
        fi
        mkdir -p "$apps_dir" "$bin_dir"
        /usr/bin/ditto "$bundle" "$app"
        if [ ! -L "$cli" ]; then ln -s "$launcher" "$cli"; fi
        "$cli" --help >/dev/null
        printf 'Installed %s and %s\n' "$app" "$cli"
        ;;
    *)
        printf 'Usage: %s --build | --install\n' "$0" >&2
        exit 2
        ;;
esac
