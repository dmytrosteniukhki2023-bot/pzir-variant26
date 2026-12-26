from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import os
from pathlib import Path
import sqlite3
from typing import Literal, Optional
import uuid

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(PROJECT_DIR / ".env", override=False)

_configured_db_path = Path(os.environ.get("SQLITE_PATH", "cooling_variant26.db")).expanduser()
if not _configured_db_path.is_absolute():
    _configured_db_path = PROJECT_DIR / _configured_db_path
DB_PATH = str(_configured_db_path)

TEMP_HIGH_THRESHOLD = float(os.environ.get("TEMP_THRESHOLD_C", "60.0"))
TEMP_CLEAR_THRESHOLD = float(os.environ.get("HYSTERESIS_TEMP_C", "55.0"))
FLOW_ABSENT_THRESHOLD = float(os.environ.get("FLOW_MAX_LPM", "0.1"))
HOLD_SECONDS = int(os.environ.get("HAZARD_HOLD_SECONDS", "10"))
ACK_TIMEOUT_SECONDS = int(os.environ.get("ACK_TIMEOUT_SECONDS", "10"))


class SourceType(str, Enum):
    simulated = "simulated"
    modeled_adc = "modeled_adc"
    sensor = "sensor"


class MetricReading(BaseModel):
    value: float
    unit: str


class TelemetryMetrics(BaseModel):
    temperature_c: MetricReading
    flow_lmin: MetricReading


class TelemetryEvent(BaseModel):
    schema_version: int = Field(..., ge=1)
    event_id: str = Field(..., min_length=1, max_length=128)
    device_id: str = Field(..., min_length=1, max_length=64)
    observed_at: str
    source: SourceType
    metrics: TelemetryMetrics


class AckPayload(BaseModel):
    type: Literal["ack"] = "ack"
    schema_version: int = Field(default=1, ge=1)
    command_id: str = Field(..., min_length=1, max_length=128)
    device_id: str = Field(..., min_length=1, max_length=64)
    status: Literal["applied", "failed", "rejected"]
    ack_at: Optional[str] = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso_utc(ts_str: str) -> datetime:
    normalized = ts_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError("Timestamp must include timezone (e.g. Z)")
    return dt.astimezone(timezone.utc)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                received_at TEXT NOT NULL,
                temperature_c REAL NOT NULL,
                temperature_unit TEXT NOT NULL,
                flow_lmin REAL NOT NULL,
                flow_unit TEXT NOT NULL,
                source TEXT NOT NULL,
                state_after TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_device_obs
                ON events(device_id, observed_at);

            CREATE TABLE IF NOT EXISTS device_state (
                device_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                condition_since TEXT,
                alarm_active INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS commands (
                command_id TEXT PRIMARY KEY,
                device_id TEXT NOT NULL,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                ack_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_commands_device_issued
                ON commands(device_id, issued_at DESC);
            """
        )


def expire_overdue_commands(conn: sqlite3.Connection, now_dt: datetime) -> None:
    rows = conn.execute(
        "SELECT command_id, expires_at FROM commands WHERE status IN ('created', 'sent')"
    ).fetchall()
    for row in rows:
        exp_dt = parse_iso_utc(row["expires_at"])
        if now_dt > exp_dt:
            conn.execute(
                "UPDATE commands SET status = 'unknown' WHERE command_id = ? AND status IN ('created', 'sent')",
                (row["command_id"],),
            )


def get_or_create_state(conn: sqlite3.Connection, device_id: str, now_iso: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM device_state WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO device_state (device_id, state, condition_since, alarm_active, updated_at)
            VALUES (?, 'NORMAL', NULL, 0, ?)
            """,
            (device_id, now_iso),
        )
        row = conn.execute(
            "SELECT * FROM device_state WHERE device_id = ?",
            (device_id,),
        ).fetchone()
    return row


def create_command(conn: sqlite3.Connection, device_id: str, action: str, now_dt: datetime) -> dict:
    cmd = {
        "type": "command",
        "schema_version": 1,
        "command_id": f"cmd-{uuid.uuid4().hex[:12]}",
        "device_id": device_id,
        "action": action,
        "issued_at": to_iso(now_dt),
        "expires_at": to_iso(now_dt + timedelta(seconds=ACK_TIMEOUT_SECONDS)),
    }
    conn.execute(
        """
        INSERT INTO commands (command_id, device_id, action, status, issued_at, expires_at, ack_at)
        VALUES (?, ?, ?, 'sent', ?, ?, NULL)
        """,
        (
            cmd["command_id"],
            cmd["device_id"],
            cmd["action"],
            cmd["issued_at"],
            cmd["expires_at"],
        ),
    )
    return cmd


def validate_telemetry(ev: TelemetryEvent, now_dt: datetime) -> tuple[float, float]:
    if ev.metrics.temperature_c.unit != "C":
        raise ValueError("Unsupported temperature unit; expected 'C'")
    if ev.metrics.flow_lmin.unit != "L/min":
        raise ValueError("Unsupported flow unit; expected 'L/min'")

    temp_c = ev.metrics.temperature_c.value
    flow_lmin = ev.metrics.flow_lmin.value

    if not (-55.0 <= temp_c <= 150.0):
        raise ValueError("temperature_c out of valid range (-55.0..150.0)")
    if not (0.0 <= flow_lmin <= 200.0):
        raise ValueError("flow_lmin out of valid range (0.0..200.0)")

    obs_dt = parse_iso_utc(ev.observed_at)
    if obs_dt > now_dt + timedelta(seconds=10):
        raise ValueError("observed_at cannot be in the future")
    if now_dt - obs_dt > timedelta(hours=24):
        raise ValueError("observed_at is too old")

    return temp_c, flow_lmin


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="PZIR Course Project - Variant 26 Server", lifespan=lifespan)


@app.post("/api/telemetry")
def ingest_telemetry(ev: TelemetryEvent) -> dict:
    now_dt = utc_now()
    now_iso = to_iso(now_dt)

    try:
        temp_c, flow_lmin = validate_telemetry(ev, now_dt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid telemetry: {exc}") from exc

    obs_iso = to_iso(parse_iso_utc(ev.observed_at))

    with get_conn() as conn:
        expire_overdue_commands(conn, now_dt)
        state_row = get_or_create_state(conn, ev.device_id, now_iso)

        existing = conn.execute(
            "SELECT event_id, state_after FROM events WHERE event_id = ?",
            (ev.event_id,),
        ).fetchone()
        if existing is not None:
            return {
                "status": "duplicate_ignored",
                "event_id": ev.event_id,
                "state": existing["state_after"],
                "command": None,
            }

        high_temp = temp_c > TEMP_HIGH_THRESHOLD
        no_flow = flow_lmin <= FLOW_ABSENT_THRESHOLD
        hazard_cond = high_temp and no_flow

        current_state = state_row["state"]
        cond_since_str = state_row["condition_since"]
        alarm_active = bool(state_row["alarm_active"])
        emitted_command: Optional[dict] = None

        if hazard_cond:
            if not cond_since_str:
                cond_since_str = obs_iso
                if not alarm_active:
                    current_state = "PRE_ALARM"
            else:
                since_dt = parse_iso_utc(cond_since_str)
                obs_dt = parse_iso_utc(obs_iso)
                held_seconds = (obs_dt - since_dt).total_seconds()
                if held_seconds >= HOLD_SECONDS and not alarm_active:
                    alarm_active = True
                    current_state = "ALARM_PENDING_ACK"
                    emitted_command = create_command(conn, ev.device_id, "alarm_on", now_dt)
                elif not alarm_active:
                    current_state = "PRE_ALARM"
        else:
            cond_since_str = None
            if alarm_active and temp_c <= TEMP_CLEAR_THRESHOLD and not no_flow:
                alarm_active = False
                current_state = "NORMAL"
                emitted_command = create_command(conn, ev.device_id, "alarm_off", now_dt)
            elif not alarm_active:
                current_state = "NORMAL"

        conn.execute(
            """
            INSERT INTO events (
                event_id, device_id, observed_at, received_at,
                temperature_c, temperature_unit, flow_lmin, flow_unit,
                source, state_after
            ) VALUES (?, ?, ?, ?, ?, 'C', ?, 'L/min', ?, ?)
            """,
            (
                ev.event_id,
                ev.device_id,
                obs_iso,
                now_iso,
                temp_c,
                flow_lmin,
                ev.source.value,
                current_state,
            ),
        )

        conn.execute(
            """
            UPDATE device_state
            SET state = ?, condition_since = ?, alarm_active = ?, updated_at = ?
            WHERE device_id = ?
            """,
            (current_state, cond_since_str, int(alarm_active), now_iso, ev.device_id),
        )
        conn.commit()

    return {
        "status": "accepted",
        "event_id": ev.event_id,
        "state": current_state,
        "command": emitted_command,
    }


@app.post("/api/ack")
def ingest_ack(ack: AckPayload) -> dict:
    now_dt = utc_now()
    now_iso = to_iso(now_dt)
    try:
        ack_dt = parse_iso_utc(ack.ack_at) if ack.ack_at else now_dt
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid ACK timestamp: {exc}") from exc
    if ack_dt > now_dt + timedelta(seconds=10) or now_dt - ack_dt > timedelta(hours=24):
        raise HTTPException(status_code=400, detail="ACK timestamp is outside the accepted time window")
    ack_iso = to_iso(ack_dt)

    with get_conn() as conn:
        expire_overdue_commands(conn, now_dt)
        cmd_row = conn.execute(
            "SELECT * FROM commands WHERE command_id = ?",
            (ack.command_id,),
        ).fetchone()
        if cmd_row is None:
            raise HTTPException(status_code=404, detail="Unknown command_id")
        if cmd_row["device_id"] != ack.device_id:
            raise HTTPException(status_code=400, detail="device_id mismatch")

        if cmd_row["status"] in ("applied", "rejected", "unknown"):
            return {
                "status": "already_finalized",
                "command_id": ack.command_id,
                "command_status": cmd_row["status"],
            }

        final_status = "applied" if ack.status == "applied" else "rejected"
        conn.execute(
            "UPDATE commands SET status = ?, ack_at = ? WHERE command_id = ?",
            (final_status, ack_iso, ack.command_id),
        )

        if final_status == "applied" and cmd_row["action"] == "alarm_on":
            conn.execute(
                "UPDATE device_state SET state = 'ALARM_ACTIVE', alarm_active = 1, updated_at = ? WHERE device_id = ?",
                (now_iso, ack.device_id),
            )
        elif final_status == "applied" and cmd_row["action"] == "alarm_off":
            conn.execute(
                "UPDATE device_state SET state = 'NORMAL', alarm_active = 0, condition_since = NULL, updated_at = ? WHERE device_id = ?",
                (now_iso, ack.device_id),
            )
        elif final_status == "rejected" and cmd_row["action"] == "alarm_on":
            conn.execute(
                "UPDATE device_state SET state = 'PRE_ALARM', alarm_active = 0, updated_at = ? WHERE device_id = ?",
                (now_iso, ack.device_id),
            )
        elif final_status == "rejected" and cmd_row["action"] == "alarm_off":
            conn.execute(
                "UPDATE device_state SET state = 'ALARM_ACTIVE', alarm_active = 1, updated_at = ? WHERE device_id = ?",
                (now_iso, ack.device_id),
            )

        conn.commit()

    return {
        "type": "ack",
        "status": "ok",
        "command_id": ack.command_id,
        "command_status": final_status,
        "ack_at": ack_iso,
    }


@app.get("/api/devices/{device_id}/latest")
def get_latest(device_id: str) -> dict:
    now_dt = utc_now()
    with get_conn() as conn:
        expire_overdue_commands(conn, now_dt)
        state_row = conn.execute(
            "SELECT * FROM device_state WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        latest_event = conn.execute(
            "SELECT * FROM events WHERE device_id = ? ORDER BY observed_at DESC, received_at DESC LIMIT 1",
            (device_id,),
        ).fetchone()
        latest_cmd = conn.execute(
            "SELECT * FROM commands WHERE device_id = ? ORDER BY issued_at DESC LIMIT 1",
            (device_id,),
        ).fetchone()
        conn.commit()

    return {
        "device_id": device_id,
        "system_state": dict(state_row) if state_row else None,
        "latest_event": dict(latest_event) if latest_event else None,
        "latest_command": dict(latest_cmd) if latest_cmd else None,
    }


@app.get("/api/devices/{device_id}/events")
def get_events(device_id: str, limit: int = Query(default=30, ge=1, le=100)) -> dict:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM events
            WHERE device_id = ?
            ORDER BY observed_at ASC, received_at ASC
            LIMIT ?
            """,
            (device_id, limit),
        ).fetchall()

    return {
        "device_id": device_id,
        "count": len(rows),
        "events": [dict(r) for r in rows],
    }
