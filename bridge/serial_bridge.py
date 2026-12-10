#!/usr/bin/env python3
"""
USB Serial Bridge for the Intelligent Solar Water Pump Controller.

The ESP32 prints one telemetry line per cycle:
    TEL:{"soil_moisture":..., ...}

This script reads those lines from the Arduino/USB port, POSTs them to the
online FastAPI backend, and writes the command response back to the ESP32:
    CMD:{"mode":"AUTO","manual_pwm":0,"recommended_pwm":165,"target_moisture":59.0}

Usage (auto-detects port/baud/DTR):
    pip install -r bridge/requirements.txt
    python bridge/serial_bridge.py --url https://your-app.onrender.com

Or pin the port:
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

BAUD_CANDIDATES = [115200, 9600, 57600]
DTR_MODES = ["none", "low"]


def all_ports() -> list:
    return list(list_ports.comports())


def open_serial(port: str, baud: int, dtr_rts: str) -> serial.Serial:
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

    time.sleep(1.5)
    ser.reset_input_buffer()
    return ser


def has_readable_data(ser: serial.Serial, seconds: float = 4.5) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        raw = ser.readline()
        if not raw:
            continue
        line = raw.decode("utf-8", errors="ignore")
        if "TEL:" in line or "Solar Pump Controller" in line or "USB Bridge" in line:
            return True
    return False


def probe_port(port: str, bauds, modes, seconds: float = 4.5) -> serial.Serial:
    for baud in bauds:
        for mode in modes:
            try:
                ser = open_serial(port, baud, mode)
            except serial.SerialException as exc:
                print(f"  [!] {port} @ {baud} ({mode}): {exc}")
                return None

            if has_readable_data(ser, seconds):
                print(f"  [OK] {port} @ {baud} baud, DTR/RTS={mode}")
                return ser

            ser.close()

    return None


def connect(preferred_port: str) -> serial.Serial:
    comports = all_ports()
    if not comports:
        sys.exit("No serial ports found. Connect the ESP32 with a USB cable.")

    print("Ports found:")
    for p in comports:
        print(f"  {p.device}: {p.description}")

    descriptions = {p.device: (p.description or "") for p in comports}
    ports = [p.device for p in comports]
    if preferred_port:
        ports = [preferred_port] + [p for p in ports if p != preferred_port]

    for port in ports:
        desc = descriptions.get(port, "")
        is_bt = "bluetooth" in desc.lower()
        bauds = [115200] if is_bt else BAUD_CANDIDATES
        modes = ["none"] if is_bt else DTR_MODES
        seconds = 9.0 if is_bt else 4.5

        print(f"[..] probing {port} ({desc or 'unknown'}) ...")
        ser = probe_port(port, bauds, modes, seconds)
        if ser is not None:
            return ser

    # last resort: try the high DTR/RTS state on each port at 115200
    for port in ports:
        try:
            ser = open_serial(port, 115200, "high")
        except serial.SerialException:
            continue
        if has_readable_data(ser):
            print(f"  [OK] {port} @ 115200 baud, DTR/RTS=high")
            return ser
        ser.close()

    sys.exit(
        "Could not find readable ESP32 data on any port/baud.\n"
        "Check that the USB cable is data-capable, close the Arduino IDE, "
        "and confirm code.ino is running in USB Bridge Mode."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="ESP32 serial -> Render bridge")
    parser.add_argument("--port", help="Preferred serial port (auto-detects if omitted)")
    parser.add_argument("--url", default="https://intelligent-solar-pump-controller.onrender.com")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()

    telemetry_url = args.url.rstrip("/") + "/api/telemetry"
    print(f"Backend: {telemetry_url}")
    print("Close the Arduino Serial Monitor before running this script.\n")

    while True:
        try:
            ser = connect(args.port)
        except KeyboardInterrupt:
            print("\nStopped.")
            return
        except SystemExit as exc:
            print(exc)
            return

        try:
            print("Waiting for TEL: lines...")
            last_tel = 0.0

            while True:
                raw = ser.readline()
                if not raw:
                    if last_tel and time.time() - last_tel > 10:
                        print("[WARN] No TEL: lines for 10 s. Check code.ino / baud rate.")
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
