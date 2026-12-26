from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Optional
import uuid

import requests
import serial


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_env_file(path: Optional[str] = None) -> None:
    if path is None:
        path = str(Path(__file__).resolve().with_name(".env"))
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                os.environ.setdefault(k, v)


def open_serial_connection(port: str, baudrate: int, timeout: float):
    """Open a physical serial port or a pySerial URL such as RFC2217."""
    if "://" in port:
        return serial.serial_for_url(port, baudrate=baudrate, timeout=timeout)
    return serial.Serial(port, baudrate=baudrate, timeout=timeout)


def normalized_observed_at(value: Any, source: str) -> str:
    """Use gateway UTC for simulated frames and repair missing/stale device clocks."""
    now = datetime.now(timezone.utc)
    if source == "simulated" or not value:
        return now.isoformat().replace("+00:00", "Z")

    try:
        normalized = str(value).strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        observed = datetime.fromisoformat(normalized)
        if observed.tzinfo is None:
            return now.isoformat().replace("+00:00", "Z")
        observed = observed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return now.isoformat().replace("+00:00", "Z")

    if observed > now + timedelta(seconds=10) or now - observed > timedelta(hours=24):
        return now.isoformat().replace("+00:00", "Z")
    return observed.isoformat().replace("+00:00", "Z")


class AdafruitIOClient:
    """Клієнт для публікації телеметрії та стану в Adafruit IO Feeds (HTTP API)."""

    def __init__(
        self,
        username: Optional[str],
        active_key: Optional[str],
        feed_temp: str = "temperature",
        feed_flow: str = "flow-rate",
        feed_alarm: str = "alarm",
        timeout_s: float = 5.0,
    ) -> None:
        self.username = (username or "").strip()
        self.active_key = (active_key or "").strip()
        self.feed_temp = (feed_temp or "temperature").strip()
        self.feed_flow = (feed_flow or "flow-rate").strip()
        self.feed_alarm = (feed_alarm or "alarm").strip()
        self.timeout_s = timeout_s
        self.enabled = bool(self.username and self.active_key)

    def send_value(self, feed_key: str, value: Any) -> bool:
        if not self.enabled:
            return False

        url = f"https://io.adafruit.com/api/v2/{self.username}/feeds/{feed_key}/data"
        headers = {
            "X-AIO-Key": self.active_key,
            "Content-Type": "application/json",
        }
        payload = {"value": value}

        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=self.timeout_s)
            if resp.status_code in (200, 201):
                return True
            print(f"[AIO WARN] Feed '{feed_key}' HTTP {resp.status_code}: {resp.text}", flush=True)
            return False
        except requests.RequestException as exc:
            print(f"[AIO ERR] Feed '{feed_key}' request failed: {exc}", flush=True)
            return False

    def publish_telemetry(self, temp_c: float, flow_lmin: float, alarm_active: bool) -> None:
        if not self.enabled:
            return
        self.send_value(self.feed_temp, round(temp_c, 2))
        self.send_value(self.feed_flow, round(flow_lmin, 2))
        self.send_value(self.feed_alarm, 1 if alarm_active else 0)


class SerialGateway:
    def __init__(
        self,
        port: str,
        baudrate: int,
        server_url: str,
        device_id: str,
        default_source: str,
        aio_client: AdafruitIOClient,
        poll_interval_s: float = 2.0,
    ) -> None:
        self.port = port
        self.baudrate = baudrate
        self.server_url = server_url.rstrip("/")
        self.device_id = device_id
        self.default_source = default_source
        self.aio = aio_client
        self.poll_interval_s = poll_interval_s
        self.last_seen_command_id: Optional[str] = None

    def normalize_telemetry(self, raw_obj: dict[str, Any]) -> dict[str, Any]:
        """Приводить вхідний пакет з пристрою/Bluetooth до контракту server_app.py."""
        device_id = str(raw_obj.get("device_id") or self.device_id)
        source = str(raw_obj.get("source") or self.default_source)
        if source not in ("simulated", "modeled_adc", "sensor"):
            source = self.default_source

        observed_at = normalized_observed_at(raw_obj.get("observed_at"), source)

        event_id = str(raw_obj.get("event_id") or f"evt-{uuid.uuid4().hex[:12]}")

        if isinstance(raw_obj.get("metrics"), dict):
            temp_block = raw_obj["metrics"].get("temperature_c", {})
            flow_block = raw_obj["metrics"].get("flow_lmin", {})
            temp_val = float(temp_block.get("value"))
            temp_unit = str(temp_block.get("unit") or "C")
            flow_val = float(flow_block.get("value"))
            flow_unit = str(flow_block.get("unit") or "L/min")
        else:
            temp_val = float(raw_obj.get("temperature_c"))
            temp_unit = str(raw_obj.get("temperature_unit") or "C")
            flow_val = float(raw_obj.get("flow_lmin"))
            flow_unit = str(raw_obj.get("flow_unit") or "L/min")

        return {
            "schema_version": int(raw_obj.get("schema_version") or 1),
            "event_id": event_id,
            "device_id": device_id,
            "observed_at": observed_at,
            "source": source,
            "metrics": {
                "temperature_c": {"value": temp_val, "unit": temp_unit},
                "flow_lmin": {"value": flow_val, "unit": flow_unit},
            },
        }

    def post_telemetry(self, telemetry_payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        url = f"{self.server_url}/api/telemetry"
        try:
            resp = requests.post(url, json=telemetry_payload, timeout=5.0)
            if resp.status_code == 200:
                return resp.json()
            print(f"[SERVER WARN] /api/telemetry HTTP {resp.status_code}: {resp.text}", flush=True)
            return None
        except requests.RequestException as exc:
            print(f"[SERVER ERR] Failed to send telemetry: {exc}", flush=True)
            return None

    def send_command_to_device(self, ser: serial.Serial, cmd: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Надсилає команду по Serial/Bluetooth та чекає підтвердження ACK від пристрою."""
        cmd_id = cmd["command_id"]
        action = cmd["action"]

        command_message = {
            "type": "command",
            "schema_version": 1,
            "command_id": cmd_id,
            "device_id": self.device_id,
            "action": action,
        }
        cmd_line = json.dumps(command_message, separators=(",", ":")) + "\n"
        ser.write(cmd_line.encode("utf-8"))
        ser.flush()
        print(f"[CMD -> SERIAL] {cmd_line.strip()}", flush=True)

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if ser.in_waiting > 0:
                line = ser.readline().decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    print(f"[SERIAL RAW] {line}", flush=True)
                    continue

                if msg.get("type") == "ack" and msg.get("command_id") == cmd_id:
                    status = "applied" if msg.get("status") == "applied" else "failed"
                    return {
                        "type": "ack",
                        "schema_version": 1,
                        "command_id": cmd_id,
                        "device_id": self.device_id,
                        "status": status,
                        "ack_at": utc_now_iso(),
                    }
            time.sleep(0.05)

        return None

    def post_ack(self, ack_payload: dict[str, Any]) -> None:
        url = f"{self.server_url}/api/ack"
        try:
            resp = requests.post(url, json=ack_payload, timeout=5.0)
            print(f"[ACK -> SERVER] status={resp.status_code} body={resp.text}", flush=True)
        except requests.RequestException as exc:
            print(f"[ACK ERR] Failed to post ACK: {exc}", flush=True)

    def poll_latest_command(self, ser: serial.Serial) -> None:
        """Перевіряє останню команду на сервері (наприклад, ручне скидання або стан тривоги)."""
        url = f"{self.server_url}/api/devices/{self.device_id}/latest"
        try:
            resp = requests.get(url, timeout=4.0)
            if resp.status_code != 200:
                return
            data = resp.json()
            latest_cmd = data.get("latest_command")
            if not latest_cmd:
                return

            cmd_id = latest_cmd.get("command_id")
            cmd_status = latest_cmd.get("status")
            if cmd_id and cmd_id != self.last_seen_command_id and cmd_status == "sent":
                self.last_seen_command_id = cmd_id
                ack_payload = self.send_command_to_device(ser, latest_cmd)
                if ack_payload:
                    self.post_ack(ack_payload)
                    if ack_payload.get("status") == "applied":
                        alarm_flag = 1 if latest_cmd.get("action") == "alarm_on" else 0
                        self.aio.send_value(self.aio.feed_alarm, alarm_flag)
        except requests.RequestException:
            pass

    def handle_line(self, ser: serial.Serial, line: str) -> None:
        line = line.strip()
        if not line:
            return

        try:
            raw_obj = json.loads(line)
        except json.JSONDecodeError:
            print(f"[SERIAL LOG] {line}", flush=True)
            return

        if not isinstance(raw_obj, dict):
            return

        if raw_obj.get("type") == "ack" and raw_obj.get("command_id"):
            ack_payload = {
                "type": "ack",
                "schema_version": 1,
                "command_id": str(raw_obj["command_id"]),
                "device_id": str(raw_obj.get("device_id") or self.device_id),
                "status": "applied" if raw_obj.get("status") == "applied" else "failed",
                "ack_at": utc_now_iso(),
            }
            self.post_ack(ack_payload)
            return

        try:
            telemetry = self.normalize_telemetry(raw_obj)
        except (ValueError, TypeError) as exc:
            print(f"[TELEMETRY SKIP] Invalid payload from serial: {exc} | raw={line}", flush=True)
            return

        print(f"[TELEMETRY IN] {json.dumps(telemetry)}", flush=True)
        server_resp = self.post_telemetry(telemetry)
        if not server_resp:
            return

        state_name = str(server_resp.get("state") or "NORMAL")
        alarm_active = "ALARM" in state_name

        temp_c = telemetry["metrics"]["temperature_c"]["value"]
        flow_lmin = telemetry["metrics"]["flow_lmin"]["value"]
        self.aio.publish_telemetry(temp_c=temp_c, flow_lmin=flow_lmin, alarm_active=alarm_active)

        cmd = server_resp.get("command")
        if isinstance(cmd, dict) and cmd.get("command_id"):
            self.last_seen_command_id = cmd["command_id"]
            ack_payload = self.send_command_to_device(ser, cmd)
            if ack_payload:
                self.post_ack(ack_payload)
                if ack_payload.get("status") == "applied":
                    new_alarm_val = 1 if cmd.get("action") == "alarm_on" else 0
                    self.aio.send_value(self.aio.feed_alarm, new_alarm_val)

    def run(self) -> None:
        print(
            f"[GATEWAY START] port={self.port} baud={self.baudrate} "
            f"server={self.server_url} aio_enabled={self.aio.enabled} "
            f"feeds=({self.aio.feed_temp},{self.aio.feed_flow},{self.aio.feed_alarm})",
            flush=True,
        )
        last_poll = 0.0

        while True:
            try:
                with open_serial_connection(self.port, baudrate=self.baudrate, timeout=0.5) as ser:
                    print(f"[SERIAL OPENED] {self.port}", flush=True)
                    while True:
                        if ser.in_waiting > 0:
                            raw_line = ser.readline().decode("utf-8", errors="replace")
                            self.handle_line(ser, raw_line)

                        now = time.monotonic()
                        if now - last_poll >= self.poll_interval_s:
                            last_poll = now
                            self.poll_latest_command(ser)

                        time.sleep(0.05)
            except serial.SerialException as exc:
                print(f"[SERIAL RETRY] {exc}. Retrying in 2s...", flush=True)
                time.sleep(2.0)
            except KeyboardInterrupt:
                print("\n[GATEWAY STOP] Interrupted by user.", flush=True)
                break


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bluetooth / Serial IoT Gateway (Variant 26)")
    transport_mode = os.environ.get("TRANSPORT_MODE", "bt_spp").strip().lower()
    if transport_mode == "wokwi":
        default_port = os.environ.get("WOKWI_PORT", "rfc2217://127.0.0.1:4000")
    else:
        default_port = os.environ.get("BT_PORT") or os.environ.get("SERIAL_PORT") or "COM5"
    parser.add_argument(
        "--port",
        default=default_port,
        help="COM port or pySerial URL (Wokwi RFC2217: rfc2217://127.0.0.1:4000)",
    )
    parser.add_argument(
        "--baud",
        type=int,
        default=int(os.environ.get("BAUD_RATE") or os.environ.get("SERIAL_BAUD") or "115200"),
        help="Serial baudrate (default: 115200)",
    )
    parser.add_argument("--server", default=os.environ.get("SERVER_URL", "http://127.0.0.1:8000"), help="Backend server URL")
    parser.add_argument("--device-id", default=os.environ.get("DEVICE_ID", "cool-26"), help="Target device identifier")
    parser.add_argument(
        "--source",
        default=os.environ.get("DEFAULT_SOURCE", "sensor"),
        choices=["simulated", "modeled_adc", "sensor"],
        help="Default data source tag if not explicitly provided by device",
    )
    return parser.parse_args()


def main() -> None:
    load_env_file()
    args = parse_args()

    aio_user = os.environ.get("AIO_USERNAME") or os.environ.get("ADAFRUIT_IO_USERNAME")
    aio_key = os.environ.get("AIO_KEY") or os.environ.get("ADAFRUIT_IO_ACTIVE_KEY")
    aio_enabled_raw = os.environ.get("AIO_ENABLED", "true").strip().lower()
    aio_enabled = aio_enabled_raw in ("1", "true", "yes", "on")

    aio_client = AdafruitIOClient(
        username=aio_user if aio_enabled else None,
        active_key=aio_key if aio_enabled else None,
        feed_temp=os.environ.get("AIO_FEED_TEMP", "temperature"),
        feed_flow=os.environ.get("AIO_FEED_FLOW", "flow-rate"),
        feed_alarm=os.environ.get("AIO_FEED_ALARM", "alarm"),
    )

    gateway = SerialGateway(
        port=args.port,
        baudrate=args.baud,
        server_url=args.server,
        device_id=args.device_id,
        default_source=args.source,
        aio_client=aio_client,
    )
    gateway.run()


if __name__ == "__main__":
    main()
