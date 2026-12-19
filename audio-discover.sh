#!/usr/bin/env bash
set -u
printf '%s
' '== USB devices =='
if command -v lsusb >/dev/null 2>&1; then lsusb; else echo 'lsusb unavailable (not installed by this project)'; fi
printf '%s
' '== ALSA capture =='
arecord -l 2>&1 || true
printf '%s
' '== ALSA playback =='
aplay -l 2>&1 || true
printf '%s
' '== ALSA cards =='
cat /proc/asound/cards 2>/dev/null || true
printf '%s
' '== candidate audio controls =='
for c in wpctl pactl; do if command -v "$c" >/dev/null 2>&1; then "$c" status 2>&1 || true; fi; done
printf '%s
' 'No changes made; this is discovery only.'
