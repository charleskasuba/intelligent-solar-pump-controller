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

DTR_MODES = ["none", "low", "high"]


def pick_port() -> str:
    ports = list(list_ports.comports())
    if not ports:
        sys.exit("No serial ports found. Connect the ESP32 with a USB cable.")

    print("Available serial ports:")
    for p in ports:
        print(f"  {p.device}  {p.description}")
    print(f"Using {ports[0].device} (override with --port)")
    return ports[0].device


def open_serial(port: str, baud: int, dtr_rts: str) -> serial.Serial:
    """Open the port and set DTR/RTS so the ESP32 is not held in reset.

    Boards wire DTR/RTS to EN/GPIO0 differently. If those lines stay
    asserted the sketch never runs and the PC reads garbage.
    """
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = baud
    ser.timeout = 1
    ser.open()
    time.sleep(0.2)

    try:
        if dtr_rts == "low":
            ser.dtr = False
            ser.rts = False
        elif dtr_rts == "high":
            ser.dtr = True
            ser.rts = True
        # "none": leave the driver defaults untouched
    except serial.SerialException:
        pass

    time.sleep(2.0)
    ser.reset_input_buffer()
    return ser


def has_readable_data(ser: serial.Serial, seconds: float = 4.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        raw = ser.readline()
        if not raw:
            continue
        line = raw.decode("utf-8", errors="ignore")
        if "TEL:" in line or "Solar Pump Controller" in line or "USB Bridge" in line:
            return True
    return False


def connect(port: str, baud: int, mode: str) -> serial.Serial:
    if mode != "auto":
        return open_serial(port, baud, mode)

    for candidate in DTR_MODES:
        print(f"[..] probing DTR/RTS={candidate} ...")
        ser = open_serial(port, baud, candidate)
        if has_readable_data(ser):
            print(f"[OK] board responds with DTR/RTS={candidate}")
            return ser
        ser.close()

    print("[WARN] No readable data for any DTR/RTS mode; using low.")
    return open_serial(port, baud, "low")


def main() -> None:
    parser = argparse.ArgumentParser(description="ESP32 serial -> Render bridge")
    parser.add_argument("--port", help="Serial port, e.g. COM13 or /dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument(
        "--dtr-rts",
        choices=["auto", "low", "high", "none"],
        default="auto",
        help="DTR/RTS state after opening (auto tries all)",
    )
    parser.add_argument(
        "--url",
        default="https://intelligent-solar-pump-controller.onrender.com",
        help="Backend base URL (no trailing slash)",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    port = args.port or pick_port()
    telemetry_url = args.url.rstrip("/") + "/api/telemetry"

    print(f"Serial : {port} @ {args.baud}  (DTR/RTS: {args.dtr_rts})")
    print(f"Backend: {telemetry_url}")
    print("Close the Arduino Serial Monitor before running this script.\n")

    while True:
        try:
            ser = connect(port, args.baud, args.dtr_rts)
        except serial.SerialException as exc:
            print(f"[SERIAL] {exc}. Reconnecting in 3 s...")
            time.sleep(3)
            continue
        except KeyboardInterrupt:
            print("\nStopped.")
            return

        try:
            print("Waiting for TEL: lines...")
            last_tel = 0.0

            while True:
                raw = ser.readline()
                if not raw:
                    if last_tel and time.time() - last_tel > 10:
                        print(
                            "[WARN] No TEL: lines for 10 s. Check that code.ino "
                            "is running (USB Bridge Mode) and the baud rate."
                        )
                        last_tel = time.time()
                    continue

                line = raw.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue

                if not line.startswith("TEL:"):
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
        finally:
            try:
                ser.close()
            except serial.SerialException:
                pass


if __name__ == "__main__":
    main()
