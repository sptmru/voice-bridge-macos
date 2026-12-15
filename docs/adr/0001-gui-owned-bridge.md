# Own microphone capture in the macOS GUI session

The bridge must survive closing its terminal, remain inactive until explicitly enabled, and obtain normal macOS microphone consent. Launching a GUI accessory app gives macOS a visible owner with a microphone purpose string. The same app owns the local supervisor for commands from both the menu and the CLI.

A terminal-owned detached process ties consent and attribution to the launcher. A bare LaunchAgent starts without a reliable interactive microphone-consent path. Both approaches make it harder to give the user a consistent indicator and a single place to stop capture. The app uses the system authorization prompt and stays available until the user quits it.
