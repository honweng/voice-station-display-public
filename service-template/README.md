# Service templates

These user-unit examples are templates; review their paths and device settings before installing them.

1. Set the capture and playback ALSA names in `~/.config/voice-station/audio-devices.env` using `audio-devices.env.example`.
2. Create the project virtual environment and install the requirements. Confirm the display hardware and serial permissions.
3. Install `voice-station.service.example` as `~/.config/systemd/user/voice-station.service` and `display.service.example` as `~/.config/systemd/user/voice-station-display.service`.
4. Run `systemd-analyze --user verify` on both installed units before enabling them.

The voice unit launches the native duplex bridge after the Gateway and appends both stdout and stderr to `~/.local/state/voice-station/bridge.log`, so the display reader can see lifecycle and thinking events. The display service reads those events and checks the `voice-station.service` unit for bridge activity. Its `RuntimeDirectory` provisions the private socket directory used for speech signals. Run only one bridge instance at a time.