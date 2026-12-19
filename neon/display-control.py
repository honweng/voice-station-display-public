#!/usr/bin/env python3
"""Manual TURZX control. Run with the Assistant display virtual environment."""
import argparse
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / "boot-preview"))
from display_engine.turzx import RevADisplay, _header

UNIT = "station-display.service"


def service(action):
    subprocess.run(["systemctl", "--user", action, UNIT], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("on", "off", "reset"))
    args = parser.parse_args()
    if args.action == "on":
        # Restart also restores a panel that is already in automatic screen-off.
        service("restart")
        return
    service("stop")
    display = RevADisplay()
    off_succeeded = False
    try:
        display.open()
        if args.action == "off":
            display.screen_power(False)
            display._serial.flush()
            off_succeeded = True
        else:
            # Rev A RESET command, as in the upstream driver. No firmware write.
            display._write(_header(101))
            display._serial.flush()
    finally:
        display.close()
        if not off_succeeded:
            if args.action == "reset":
                time.sleep(5)  # Allow USB re-enumeration.
            service("start")


if __name__ == "__main__":
    main()
