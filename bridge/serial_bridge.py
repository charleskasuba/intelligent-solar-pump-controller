#!/usr/bin/env python3
"""
USB Serial Bridge for the Intelligent Solar Water Pump Controller.

The ESP32 prints one telemetry line per cycle:
    TEL:{"soil_moisture":..., ...}

This script reads those lines from the Arduino/USB port, POSTs them to the
online FastAPI backend, and writes the command response back to the ESP32:
    CMD:{"mode":"AUTO","manual_pwm":0,"recommended_pwm":165,"target_moisture":59.0}

Usage:
    pip install -r bridge/requirements.txt
    python bridge/serial_bridge.py --port COM13 --url https://your-app.onrender.com

Close the Arduino Serial Monitor before running (it locks the port).
"""

import argparse
import json
import sys
import time

import requests
import serial
from serial.tools import list_ports


def pick_port() -> str:
    ports = list(list_ports.comports())
    if not ports:
        sys.exit("No serial ports found. Connect the ESP32 with a USB cable.")

    print("Available serial ports:")
    for p in ports:
        print(f"  {p.device}  {p.description}")
    print(f"Using {ports[0].device} (override with --port)")
    return ports[0].device


def open_serial(port: str, baud: int) -> serial.Serial:
    """Open the port WITHOUT holding the ESP32 in reset.

    On many ESP32 boards RTS is wired to EN (reset) and DTR to GPIO0.
    If those lines stay asserted the sketch never runs and the PC reads
    garbage. We force both low and clear the boot noise.
    """
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = 1
    try:
        ser.dtr = False
        ser.rts = False
    except serial.SerialException:
        pass
    ser.open()
    try:
        # Reset into normal boot: GPIO0 high (DTR low), pulse EN low (RTS high).
        ser.dtr = False
        ser.rts = True
        time.sleep(0.15)
        ser.rts = False
    except serial.SerialException:
        pass
    time.sleep(1.5)
    ser.reset_input_buffer()
    return ser


def main() -> None:
    parser = argparse.ArgumentParser(description="ESP32 serial -> Render bridge")
    parser.add_argument("--port", help="Serial port, e.g. COM13 or /dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument(
        "--url",
        default="https://intelligent-solar-pump-controller.onrender.com",
        help="Backend base URL (no trailing slash)",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    port = args.port or pick_port()
    telemetry_url = args.url.rstrip("/") + "/api/telemetry"

    print(f"Serial : {port} @ {args.baud}")
    print(f"Backend: {telemetry_url}")
    print("Close the Arduino Serial Monitor before running this script.\n")

    while True:
        try:
            with open_serial(port, args.baud) as ser:
                print(f"Connected to {port}. Waiting for TEL: lines...")
                last_tel = 0.0

                while True:
                    raw = ser.readline()
                    if not raw:
                        if last_tel and time.time() - last_tel > 10:
                            print(
                                "[WARN] No TEL: lines for 10 s. Check the board is "
                                "running code.ino (USB Bridge Mode) and the baud rate."
                            )
                            last_tel = time.time()
                        continue

                    line = raw.decode("utf-8", errors="ignore").strip()
                    if not line:
                        continue

                    if not line.startswith("TEL:"):
                        # Boot log / debug output. Keep the console readable.
                        print(f"[ESP32] {line[:110]}")
                        continue

                    last_tel = time.time()

                    try:
                        payload = json.loads(line[4:])
                    except json.JSONDecodeError:
                        print(f"[WARN] Bad telemetry JSON: {line[4:][:110]}")
                        continue

                    try:
                        response = requests.post(
                            telemetry_url, json=payload, timeout=args.timeout
                        )
                    except requests.RequestException as exc:
                        print(f"[HTTP] {exc}")
                        continue

                    if response.status_code != 200:
                        print(f"[HTTP] {response.status_code}: {response.text[:160]}")
                        continue

                    try:
                        command = response.json()
                    except ValueError:
                        command = {}

                    print(
                        f"[TX] soil={payload.get('soil_moisture')} "
                        f"pwm={payload.get('pump_pwm')} -> "
                        f"mode={command.get('mode')} "
                        f"manual={command.get('manual_pwm')} "
                        f"rec={command.get('recommended_pwm')} "
                        f"target={command.get('target_moisture')}"
                    )

                    if command:
                        cmd_line = "CMD:" + json.dumps(
                            command, separators=(",", ":")
                        ) + "\n"
                        ser.write(cmd_line.encode("utf-8"))
                        ser.flush()

        except serial.SerialException as exc:
            print(f"[SERIAL] {exc}. Reconnecting in 3 s...")
            time.sleep(3)
        except KeyboardInterrupt:
            print("\nStopped.")
            return


if __name__ == "__main__":
    main()
