from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from fastapi.testclient import TestClient
import pytest

import bt_gateway
import server_app


@contextmanager
def freeze_utc_now(monkeypatch, now_dt: datetime):
    monkeypatch.setattr(server_app, "utc_now", lambda: now_dt)
    yield


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def make_event(
    *,
    event_id: str,
    observed_at: str,
    temp_c: float = 40.0,
    flow_lmin: float = 5.0,
    device_id: str = "cool-26",
    source: str = "simulated",
    temp_unit: str = "C",
    flow_unit: str = "L/min",
    schema_version: int = 1,
) -> dict:
    return {
        "schema_version": schema_version,
        "event_id": event_id,
        "device_id": device_id,
        "observed_at": observed_at,
        "source": source,
        "metrics": {
            "temperature_c": {"value": temp_c, "unit": temp_unit},
            "flow_lmin": {"value": flow_lmin, "unit": flow_unit},
        },
    }


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_cooling_v26.db"
    monkeypatch.setattr(server_app, "DB_PATH", str(db_file))
    server_app.init_db()
    with TestClient(server_app.app) as test_client:
        yield test_client


def test_t1_normal_operation_no_alarm(client: TestClient, monkeypatch):
    """T1: Нормальний режим — немає аварії та немає команди."""
    t0 = datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc)
    with freeze_utc_now(monkeypatch, t0 + timedelta(seconds=10)):
        for i in range(3):
            ev = make_event(
                event_id=f"evt-norm-{i}",
                observed_at=iso_utc(t0 + timedelta(seconds=i * 2)),
                temp_c=42.0,
                flow_lmin=4.5,
            )
            resp = client.post("/api/telemetry", json=ev)
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "accepted"
            assert data["state"] == "NORMAL"
            assert data["command"] is None


def test_t2_hold_under_10s_does_not_trigger_alarm(client: TestClient, monkeypatch):
    """T2: Умова T > 60 і потік <= 0.1 менше 10 с (8 с) не викликає аварію."""
    t0 = datetime(2026, 11, 30, 0, 1, 0, tzinfo=timezone.utc)
    with freeze_utc_now(monkeypatch, t0 + timedelta(seconds=30)):
        for idx, sec in enumerate([0, 4, 8]):
            ev = make_event(
                event_id=f"evt-short-{idx}",
                observed_at=iso_utc(t0 + timedelta(seconds=sec)),
                temp_c=65.0,
                flow_lmin=0.0,
            )
            resp = client.post("/api/telemetry", json=ev)
            assert resp.status_code == 200
            data = resp.json()
            assert data["command"] is None
            assert data["state"] in ("NORMAL", "PRE_ALARM")


def test_t3_alarm_after_10s_and_ack_applied(client: TestClient, monkeypatch):
    """T3: Умова T > 60 і потік <= 0.1 протягом >= 10 с формує alarm_on, а ACK переводить у ALARM_ACTIVE."""
    t0 = datetime(2026, 11, 30, 0, 2, 0, tzinfo=timezone.utc)
    with freeze_utc_now(monkeypatch, t0 + timedelta(seconds=30)):
        # Подія на 0-й секунді (старт відліку)
        r1 = client.post(
            "/api/telemetry",
            json=make_event(
                event_id="evt-alarm-0",
                observed_at=iso_utc(t0),
                temp_c=66.0,
                flow_lmin=0.0,
            ),
        )
        assert r1.status_code == 200
        assert r1.json()["command"] is None

        # Подія на 10-й секунді (утримання 10 с виконано)
        r2 = client.post(
            "/api/telemetry",
            json=make_event(
                event_id="evt-alarm-10",
                observed_at=iso_utc(t0 + timedelta(seconds=10)),
                temp_c=67.5,
                flow_lmin=0.0,
            ),
        )
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["state"] == "ALARM_PENDING_ACK"
        assert body2["command"] is not None
        assert body2["command"]["action"] == "alarm_on"

        cmd_id = body2["command"]["command_id"]
        ack_resp = client.post(
            "/api/ack",
            json={
                "schema_version": 1,
                "command_id": cmd_id,
                "device_id": "cool-26",
                "status": "applied",
                "ack_at": iso_utc(t0 + timedelta(seconds=11)),
            },
        )
        assert ack_resp.status_code == 200
        assert ack_resp.json()["type"] == "ack"
        assert ack_resp.json()["command_status"] == "applied"

        latest = client.get("/api/devices/cool-26/latest").json()
        assert latest["system_state"]["state"] == "ALARM_ACTIVE"
        assert latest["latest_command"]["status"] == "applied"


def test_t4_timer_resets_when_flow_restores_before_10s(client: TestClient, monkeypatch):
    """T4: Відновлення потоку до 10 с скидає накопичений інтервал аварії."""
    t0 = datetime(2026, 11, 30, 0, 3, 0, tzinfo=timezone.utc)
    with freeze_utc_now(monkeypatch, t0 + timedelta(seconds=30)):
        client.post(
            "/api/telemetry",
            json=make_event(event_id="evt-r-1", observed_at=iso_utc(t0), temp_c=64.0, flow_lmin=0.0),
        )
        client.post(
            "/api/telemetry",
            json=make_event(
                event_id="evt-r-2",
                observed_at=iso_utc(t0 + timedelta(seconds=6)),
                temp_c=64.0,
                flow_lmin=3.2,
            ),
        )
        r3 = client.post(
            "/api/telemetry",
            json=make_event(
                event_id="evt-r-3",
                observed_at=iso_utc(t0 + timedelta(seconds=12)),
                temp_c=64.0,
                flow_lmin=0.0,
            ),
        )
        assert r3.status_code == 200
        assert r3.json()["command"] is None


def test_t5_duplicate_event_id_is_idempotent(client: TestClient, monkeypatch):
    """T5: Повторний event_id не створює дубль і не викликає повторної дії."""
    t0 = datetime(2026, 11, 30, 0, 4, 0, tzinfo=timezone.utc)
    with freeze_utc_now(monkeypatch, t0 + timedelta(seconds=30)):
        ev = make_event(event_id="evt-dup-1", observed_at=iso_utc(t0), temp_c=45.0, flow_lmin=5.0)

        first = client.post("/api/telemetry", json=ev)
        second = client.post("/api/telemetry", json=ev)

        assert first.status_code == 200 and first.json()["status"] == "accepted"
        assert second.status_code == 200 and second.json()["status"] == "duplicate_ignored"

        events_resp = client.get("/api/devices/cool-26/events?limit=30").json()
        assert events_resp["count"] == 1


def test_t6_invalid_unit_or_out_of_range_rejected(client: TestClient, monkeypatch):
    """T6: Некоректна одиниця або вихід за допустимі межі відхиляється з 400."""
    t0 = datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc)
    with freeze_utc_now(monkeypatch, t0 + timedelta(seconds=30)):
        bad_unit = make_event(
            event_id="evt-bad-unit",
            observed_at=iso_utc(t0),
            temp_c=25.0,
            flow_lmin=2.0,
            temp_unit="F",
        )
        assert client.post("/api/telemetry", json=bad_unit).status_code == 400

        out_of_range = make_event(
            event_id="evt-bad-range",
            observed_at=iso_utc(t0),
            temp_c=500.0,
            flow_lmin=2.0,
        )
        assert client.post("/api/telemetry", json=out_of_range).status_code == 400


def test_t7_missing_ack_timeout_becomes_unknown(client: TestClient, monkeypatch):
    """T7: Відсутність ACK понад 10 с переводить команду у стан unknown (не applied)."""
    t0 = datetime(2026, 11, 30, 0, 6, 0, tzinfo=timezone.utc)
    current_time = [t0 + timedelta(seconds=10)]

    monkeypatch.setattr(server_app, "utc_now", lambda: current_time[0])

    client.post(
        "/api/telemetry",
        json=make_event(event_id="evt-to-0", observed_at=iso_utc(t0), temp_c=65.0, flow_lmin=0.0),
    )
    r_alarm = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-to-10",
            observed_at=iso_utc(t0 + timedelta(seconds=10)),
            temp_c=65.0,
            flow_lmin=0.0,
        ),
    )
    assert r_alarm.status_code == 200
    assert r_alarm.json()["command"]["action"] == "alarm_on"

    # Зсуваємо час за межі expires_at (10 с) без надсилання ACK
    current_time[0] = t0 + timedelta(seconds=25)
    latest = client.get("/api/devices/cool-26/latest").json()
    assert latest["latest_command"]["status"] == "unknown"
    assert latest["latest_command"]["status"] != "applied"


def test_t8_recovery_clears_alarm(client: TestClient, monkeypatch):
    """T8: При зниженні температури <= 55.0 C та відновленні потоку аварія знімається."""
    t0 = datetime(2026, 11, 30, 0, 7, 0, tzinfo=timezone.utc)
    current_time = [t0 + timedelta(seconds=30)]
    monkeypatch.setattr(server_app, "utc_now", lambda: current_time[0])

    client.post(
        "/api/telemetry",
        json=make_event(event_id="evt-rec-0", observed_at=iso_utc(t0), temp_c=68.0, flow_lmin=0.0),
    )
    r_on = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-rec-10",
            observed_at=iso_utc(t0 + timedelta(seconds=10)),
            temp_c=68.0,
            flow_lmin=0.0,
        ),
    )
    cmd_on_id = r_on.json()["command"]["command_id"]
    client.post(
        "/api/ack",
        json={
            "schema_version": 1,
            "command_id": cmd_on_id,
            "device_id": "cool-26",
            "status": "applied",
            "ack_at": iso_utc(t0 + timedelta(seconds=11)),
        },
    )

    current_time[0] = t0 + timedelta(seconds=40)
    r_off = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-rec-20",
            observed_at=iso_utc(t0 + timedelta(seconds=20)),
            temp_c=50.0,
            flow_lmin=5.0,
        ),
    )
    assert r_off.status_code == 200
    body_off = r_off.json()
    assert body_off["state"] == "NORMAL"
    assert body_off["command"] is not None
    assert body_off["command"]["action"] == "alarm_off"


def test_t9_events_limit_validation_and_unknown_device(client: TestClient):
    """T9: Валідація limit (1..100) та повернення latest для пристрою без подій."""
    bad_limit = client.get("/api/devices/cool-26/events?limit=500")
    assert bad_limit.status_code == 422

    empty_dev = client.get("/api/devices/cool-empty/latest")
    assert empty_dev.status_code == 200
    assert empty_dev.json()["latest_event"] is None


def test_t10_rejected_alarm_on_returns_to_pre_alarm_and_retries(client: TestClient, monkeypatch):
    """A rejected alarm_on ACK clears pending state so a persistent hazard can retry."""
    t0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    current_time = [t0 + timedelta(seconds=20)]
    monkeypatch.setattr(server_app, "utc_now", lambda: current_time[0])

    client.post(
        "/api/telemetry",
        json=make_event(event_id="evt-reject-on-0", observed_at=iso_utc(t0), temp_c=66.0, flow_lmin=0.0),
    )
    alarm = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-reject-on-10",
            observed_at=iso_utc(t0 + timedelta(seconds=10)),
            temp_c=66.0,
            flow_lmin=0.0,
        ),
    ).json()["command"]
    ack = client.post(
        "/api/ack",
        json={
            "type": "ack",
            "command_id": alarm["command_id"],
            "device_id": "cool-26",
            "status": "failed",
            "ack_at": iso_utc(t0 + timedelta(seconds=11)),
        },
    )
    assert ack.status_code == 200
    assert ack.json()["command_status"] == "rejected"
    assert client.get("/api/devices/cool-26/latest").json()["system_state"]["state"] == "PRE_ALARM"

    retry = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-reject-on-12",
            observed_at=iso_utc(t0 + timedelta(seconds=12)),
            temp_c=66.0,
            flow_lmin=0.0,
        ),
    )
    assert retry.status_code == 200
    assert retry.json()["command"]["action"] == "alarm_on"


def test_t11_rejected_alarm_off_keeps_alarm_active_for_retry(client: TestClient, monkeypatch):
    """A rejected alarm_off ACK keeps the alarm state active and allows another off command."""
    t0 = datetime(2026, 12, 1, 0, 1, 0, tzinfo=timezone.utc)
    current_time = [t0 + timedelta(seconds=30)]
    monkeypatch.setattr(server_app, "utc_now", lambda: current_time[0])

    client.post(
        "/api/telemetry",
        json=make_event(event_id="evt-reject-off-0", observed_at=iso_utc(t0), temp_c=66.0, flow_lmin=0.0),
    )
    alarm = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-reject-off-10",
            observed_at=iso_utc(t0 + timedelta(seconds=10)),
            temp_c=66.0,
            flow_lmin=0.0,
        ),
    ).json()["command"]
    client.post(
        "/api/ack",
        json={
            "command_id": alarm["command_id"],
            "device_id": "cool-26",
            "status": "applied",
            "ack_at": iso_utc(t0 + timedelta(seconds=11)),
        },
    )

    current_time[0] = t0 + timedelta(seconds=40)
    recovery = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-reject-off-20",
            observed_at=iso_utc(t0 + timedelta(seconds=20)),
            temp_c=50.0,
            flow_lmin=5.0,
        ),
    ).json()["command"]
    assert recovery["action"] == "alarm_off"

    rejected = client.post(
        "/api/ack",
        json={
            "command_id": recovery["command_id"],
            "device_id": "cool-26",
            "status": "rejected",
            "ack_at": iso_utc(t0 + timedelta(seconds=21)),
        },
    )
    assert rejected.status_code == 200
    latest = client.get("/api/devices/cool-26/latest").json()
    assert latest["system_state"]["state"] == "ALARM_ACTIVE"
    assert latest["system_state"]["alarm_active"] == 1

    retry = client.post(
        "/api/telemetry",
        json=make_event(
            event_id="evt-reject-off-22",
            observed_at=iso_utc(t0 + timedelta(seconds=22)),
            temp_c=50.0,
            flow_lmin=5.0,
        ),
    )
    assert retry.status_code == 200
    assert retry.json()["command"]["action"] == "alarm_off"


def test_gateway_replaces_stale_simulated_timestamp():
    """Simulated telemetry receives a current gateway UTC timestamp."""
    gateway = bt_gateway.SerialGateway(
        port="rfc2217://127.0.0.1:4000",
        baudrate=115200,
        server_url="http://127.0.0.1:8000",
        device_id="cool-26",
        default_source="simulated",
        aio_client=bt_gateway.AdafruitIOClient(None, None),
    )
    payload = gateway.normalize_telemetry(
        {
            "source": "simulated",
            "observed_at": "2026-12-18T00:00:00Z",
            "metrics": {
                "temperature_c": {"value": 65.0, "unit": "C"},
                "flow_lmin": {"value": 0.0, "unit": "L/min"},
            },
        }
    )
    observed = datetime.fromisoformat(payload["observed_at"].replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - observed).total_seconds()) < 10


def test_gateway_uses_json_command_and_ack_envelopes():
    """Both alarm actions use the same typed JSON command/ACK contract."""

    class FakeSerial:
        def __init__(self):
            self.response = b""
            self.written = b""

        @property
        def in_waiting(self):
            return len(self.response)

        def write(self, payload: bytes):
            self.written = payload
            command = json.loads(payload)
            self.response = json.dumps(
                {"type": "ack", "command_id": command["command_id"], "status": "applied"}
            ).encode("utf-8") + b"\n"

        def flush(self):
            return None

        def readline(self):
            payload, self.response = self.response, b""
            return payload

    gateway = bt_gateway.SerialGateway(
        port="rfc2217://127.0.0.1:4000",
        baudrate=115200,
        server_url="http://127.0.0.1:8000",
        device_id="cool-26",
        default_source="simulated",
        aio_client=bt_gateway.AdafruitIOClient(None, None),
    )
    for action in ("alarm_on", "alarm_off"):
        wire = FakeSerial()
        ack = gateway.send_command_to_device(wire, {"command_id": f"cmd-{action}", "action": action})
        command = json.loads(wire.written)
        assert command == {
            "type": "command",
            "schema_version": 1,
            "command_id": f"cmd-{action}",
            "device_id": "cool-26",
            "action": action,
        }
        assert ack["type"] == "ack"
        assert ack["status"] == "applied"
